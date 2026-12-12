# Standard Library
from types import SimpleNamespace
from unittest.mock import patch

# Django
from django.test import RequestFactory, TestCase
from django.utils import timezone

# Alliance Auth
from allianceauth.authentication.models import CharacterOwnership
from allianceauth.eveonline.models import EveCharacter
from allianceauth.tests.auth_utils import AuthUtils

# AA Example App
from corptools import app_settings
from corptools import models as ct_models

DEFAULT_KEYS = ('pub_data', 'assets', 'clones', 'skills', 'skill_que',
                'wallet', 'orders', 'notif', 'roles')


def _conf(**disabled):
    """A CorptoolsConfiguration stand-in with every update enabled."""
    fields = {f.name: False for f in ct_models.CorptoolsConfiguration._meta.get_fields()
              if f.name.startswith("disable_")}
    fields.update(disabled)
    return SimpleNamespace(**fields)


class TestActiveCheckKeys(TestCase):
    """
    Expected keys were recorded from is_active() before it was refactored,
    so these pin the refactor to the old rules.
    """

    def keys(self, conf=None, **settings):
        patches = [patch.object(app_settings, k, v)
                   for k, v in settings.items()]
        for p in patches:
            p.start()
        try:
            return ct_models.CharacterAudit.active_check_keys(conf or _conf())
        finally:
            for p in patches:
                p.stop()

    def test_default(self):
        self.assertEqual(self.keys(), DEFAULT_KEYS)

    def test_mail_module_on(self):
        self.assertEqual(self.keys(CT_CHAR_MAIL_MODULE=True),
                         DEFAULT_KEYS + ('mails',))

    def test_update_disabled_in_config(self):
        self.assertEqual(self.keys(_conf(disable_update_assets=True)),
                         tuple(k for k in DEFAULT_KEYS if k != 'assets'))

    def test_module_ignored_for_activity(self):
        self.assertEqual(
            self.keys(CT_CHAR_ACTIVE_IGNORE_SKILLS_MODULE=False,
                      CT_CHAR_SKILLS_MODULE=True),
            DEFAULT_KEYS)
        self.assertEqual(
            self.keys(CT_CHAR_ACTIVE_IGNORE_SKILLS_MODULE=True),
            tuple(k for k in DEFAULT_KEYS if k not in ('skills', 'skill_que')))

    def test_pub_data_follows_ignore_corp_history(self):
        self.assertIn('pub_data',
                      self.keys(CT_CHAR_ACTIVE_IGNORE_CORP_HISTORY=True))
        self.assertNotIn('pub_data',
                         self.keys(CT_CHAR_ACTIVE_IGNORE_CORP_HISTORY=False))

    def test_mercenary_sections_follow_structures_module(self):
        on = dict(CT_CHAR_ACTIVE_IGNORE_MERCENARY_DENS_MODULE=False,
                  CT_CHAR_ACTIVE_IGNORE_MERCENARY_TACTICAL_OPERATIONS_MODULE=False)
        self.assertEqual(
            self.keys(CT_CHAR_STRUCTURES_MODULE=True, **on)[-2:],
            ('mercenary_dens', 'mercenary_tactical_operations'))
        self.assertNotIn('mercenary_dens',
                         self.keys(CT_CHAR_STRUCTURES_MODULE=False, **on))

    def test_loads_config_when_not_given(self):
        with patch.object(ct_models.CorptoolsConfiguration, "get_solo",
                          return_value=_conf(disable_update_roles=True)) as solo:
            keys = ct_models.CharacterAudit.active_check_keys()
        solo.assert_called_once()
        self.assertNotIn('roles', keys)


class TestIsActiveBulk(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.user = AuthUtils.create_user("active_bulk")
        now = timezone.now().isoformat()
        cls.audits = []
        for i in range(5):
            char = EveCharacter.objects.create(
                character_id=9000 + i, character_name=f"Bulk {i}",
                corporation_id=1, corporation_name="C", corporation_ticker="C")
            CharacterOwnership.objects.create(
                user=cls.user, character=char, owner_hash=f"bulk{i}")
            cls.audits.append(ct_models.CharacterAudit.objects.create(
                character=char, active=True,
                update_timestamps={k: now for k in DEFAULT_KEYS}))
        cls.user.profile.main_character = cls.audits[0].character
        cls.user.profile.save()

    def solo(self):
        return patch.object(
            ct_models.CorptoolsConfiguration, "get_solo",
            wraps=ct_models.CorptoolsConfiguration.get_solo)

    def test_precomputed_args_skip_config_load(self):
        keys = ct_models.CharacterAudit.active_check_keys()
        time_ref = ct_models.CharacterAudit.active_time_ref()
        with self.solo() as solo:
            for audit in self.audits:
                self.assertTrue(audit.is_active(keys, time_ref))
        solo.assert_not_called()

    def test_without_args_matches_precomputed(self):
        keys = ct_models.CharacterAudit.active_check_keys()
        time_ref = ct_models.CharacterAudit.active_time_ref()
        self.audits[1].update_timestamps = {}
        self.audits[1].save()
        for audit in self.audits:
            self.assertEqual(audit.is_active(),
                             audit.is_active(keys, time_ref))

    def test_still_saves_changed_active_flag(self):
        audit = self.audits[2]
        audit.update_timestamps = {}
        audit.save()
        audit.is_active(ct_models.CharacterAudit.active_check_keys(),
                        ct_models.CharacterAudit.active_time_ref())
        audit.refresh_from_db()
        self.assertFalse(audit.active)

    def test_fully_loaded_filter_loads_config_once(self):
        _filter = ct_models.FullyLoadedFilter.objects.create(
            name="x", description="y")
        with self.solo() as solo:
            result = _filter.audit_filter([self.user])
        self.assertEqual(solo.call_count, 1)
        self.assertTrue(result[self.user.id]["check"])

    def test_menu_badge_loads_config_once(self):
        # AA Example App
        from corptools.auth_hooks import MemberAudit
        AuthUtils.add_permission_to_user_by_name(
            "corptools.view_characteraudit", self.user)
        self.user.refresh_from_db()
        request = RequestFactory().get("/")
        request.user = self.user
        menu = MemberAudit()
        with self.solo() as solo, \
                patch("corptools.auth_hooks.MenuItemHook.render",
                      return_value="menu"):
            menu.render(request)
        self.assertEqual(solo.call_count, 1)
        self.assertEqual(menu.count, None)
