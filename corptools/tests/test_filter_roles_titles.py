# Django
from django.contrib.auth.models import User
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, TransactionTestCase

# Alliance Auth
from allianceauth.authentication.models import CharacterOwnership
from allianceauth.eveonline.models import (
    EveAllianceInfo,
    EveCharacter,
    EveCorporationInfo,
)
from allianceauth.tests.auth_utils import AuthUtils

# AA Example App
from corptools import models as ct_models

NO_ROLES = {}


class RolesTitlesFixtures(TestCase):
    """
    Users (first character is the main). Roles None = audit but no
    CharacterRoles row, "noaudit" = no CharacterAudit at all.
      dirmain     - main director, alt has an empty roles row
      diralt      - main empty roles row, alt (Corp Two, alliance) director
                    with Title One
      acct        - main accountant + station manager
      noroles     - main has an empty roles row
      norolesdata - main has an audit but roles never pulled
      noaudit     - main has no audit
      nochars     - owns no characters
      nomain      - director character, but no main set
    """

    @classmethod
    def setUpTestData(cls):
        cls.alliance = EveAllianceInfo.objects.create(
            alliance_id=61, alliance_name="Role Alliance",
            alliance_ticker="RA", executor_corp_id=602)
        cls.corp1 = EveCorporationInfo.objects.create(
            corporation_id=601, corporation_name="Corp One",
            corporation_ticker="ONE", member_count=1)
        cls.corp2 = EveCorporationInfo.objects.create(
            corporation_id=602, corporation_name="Corp Two",
            corporation_ticker="TWO", member_count=1, alliance=cls.alliance)
        cls.title1 = ct_models.CharacterTitle.objects.create(
            corporation_id=602, corporation_name="Corp Two",
            title="Title One", title_id=1)
        cls.title2 = ct_models.CharacterTitle.objects.create(
            corporation_id=602, corporation_name="Corp Two",
            title="Title Two", title_id=2)
        cls._next_id = 6000

        cls.u_dirmain = cls._user(
            "dirmain", [(601, {"director": True}), (601, NO_ROLES)])
        cls.u_diralt = cls._user(
            "diralt", [(601, NO_ROLES),
                       (602, {"director": True, "titles": [cls.title1]})])
        cls.u_acct = cls._user(
            "acct", [(601, {"accountant": True, "station_manager": True})])
        cls.u_noroles = cls._user("noroles", [(601, NO_ROLES)])
        cls.u_norolesdata = cls._user("norolesdata", [(601, None)])
        cls.u_noaudit = cls._user("noaudit", [(601, "noaudit")])
        cls.u_nochars = AuthUtils.create_user("rt_nochars")
        cls.u_nomain = cls._user("nomain", [(601, {"director": True})])
        cls.u_nomain.profile.main_character = None
        cls.u_nomain.profile.save()

    @classmethod
    def _user(cls, name, chars):
        user = AuthUtils.create_user(f"rt_{name}")
        for i, (cid, roles) in enumerate(chars):
            corp = cls.corp1 if cid == 601 else cls.corp2
            cls._next_id += 1
            alliance = {}
            if corp.alliance:
                alliance = dict(
                    alliance_id=corp.alliance.alliance_id,
                    alliance_name=corp.alliance.alliance_name,
                    alliance_ticker=corp.alliance.alliance_ticker)
            char = EveCharacter.objects.create(
                character_id=cls._next_id, character_name=f"{name} {i}",
                corporation_id=cid, corporation_name=corp.corporation_name,
                corporation_ticker=corp.corporation_ticker, **alliance)
            CharacterOwnership.objects.create(
                user=user, character=char, owner_hash=f"rt{cls._next_id}")
            if i == 0:
                user.profile.main_character = char
                user.profile.save()
            if roles == "noaudit":
                continue
            audit = ct_models.CharacterAudit.objects.create(character=char)
            if roles is None:
                continue
            roles = dict(roles)
            titles = roles.pop("titles", [])
            row = ct_models.CharacterRoles.objects.create(
                character=audit, **roles)
            row.titles.add(*titles)
        return user

    def _users(self):
        return User.objects.filter(username__startswith="rt_")

    def assert_paths_agree(self, _filter):
        """secure groups (process_filter) and auth reports must match."""
        bulk = _filter.audit_filter(self._users())
        for user in self._users():
            self.assertEqual(_filter.process_filter(user),
                             bulk[user.id]["check"], user.username)
        return bulk

    def checks(self, result):
        """{username suffix: check} for compact assertions."""
        names = dict(self._users().values_list("id", "username"))
        return {names[uid][3:]: r["check"] for uid, r in result.items()
                if uid in names}


class TestRolefilter(RolesTitlesFixtures):

    def _filter(self, **kwargs):
        return ct_models.Rolefilter.objects.create(
            name="Roles", description="Has roles", **kwargs)

    def test_director(self):
        result = self.assert_paths_agree(self._filter(has_director=True))
        self.assertEqual(self.checks(result), {
            "dirmain": True, "diralt": True, "acct": False, "noroles": False,
            "norolesdata": False, "noaudit": False, "nochars": False,
            "nomain": True,
        })
        self.assertEqual(result[self.u_dirmain.id]["message"], "dirmain 0")
        self.assertEqual(result[self.u_diralt.id]["message"], "diralt 1")
        self.assertEqual(result[self.u_noroles.id]["message"], "")

    def test_any_selected_role_matches(self):
        result = self.assert_paths_agree(
            self._filter(has_director=True, has_accountant=True))
        self.assertTrue(result[self.u_acct.id]["check"])
        self.assertEqual(result[self.u_acct.id]["message"], "acct 0")

        result = self.assert_paths_agree(
            self._filter(has_station_manager=True))
        self.assertEqual(
            [k for k, v in self.checks(result).items() if v], ["acct"])

        result = self.assert_paths_agree(
            self._filter(has_personnel_manager=True))
        self.assertFalse(any(self.checks(result).values()))

    def test_main_only(self):
        result = self.assert_paths_agree(
            self._filter(has_director=True, character_scope="main"))
        self.assertTrue(result[self.u_dirmain.id]["check"])
        self.assertFalse(result[self.u_diralt.id]["check"])
        self.assertFalse(result[self.u_nomain.id]["check"])

    def test_corp_and_alliance_scope(self):
        _filter = self._filter(has_director=True)
        _filter.corps_filter.add(self.corp2)
        result = self.assert_paths_agree(_filter)
        self.assertEqual([k for k, v in self.checks(result).items() if v],
                         ["diralt"])

        _filter = self._filter(has_director=True)
        _filter.alliances_filter.add(self.alliance)
        result = self.assert_paths_agree(_filter)
        self.assertEqual([k for k, v in self.checks(result).items() if v],
                         ["diralt"])

    def test_no_roles_selected_fails(self):
        result = self.assert_paths_agree(self._filter())
        self.assertFalse(any(self.checks(result).values()))

    # New behaviour from here on.

    def test_no_roles_data_message(self):
        result = self._filter(has_director=True).audit_filter(self._users())
        for user in (self.u_norolesdata, self.u_noaudit, self.u_nochars):
            self.assertEqual(result[user.id],
                             {"message": "No Roles Data", "check": False},
                             user.username)

    def test_reversed(self):
        result = self.assert_paths_agree(
            self._filter(has_director=True, reversed_logic=True))
        self.assertEqual(self.checks(result), {
            "dirmain": False, "diralt": False, "acct": True, "noroles": True,
            # No roles data always fails, even reversed.
            "norolesdata": False, "noaudit": False, "nochars": False,
            "nomain": False,
        })

    def test_reversed_unconfigured_still_fails(self):
        result = self._filter(reversed_logic=True).audit_filter(self._users())
        self.assertFalse(any(self.checks(result).values()))

    def test_alts_only(self):
        result = self.assert_paths_agree(
            self._filter(has_director=True, character_scope="alts"))
        self.assertFalse(result[self.u_dirmain.id]["check"])
        self.assertTrue(result[self.u_diralt.id]["check"])
        # No main, so every character counts as an alt.
        self.assertTrue(result[self.u_nomain.id]["check"])

    def test_alts_only_with_no_alts_is_no_data(self):
        result = self._filter(
            has_director=True, character_scope="alts", reversed_logic=True
        ).audit_filter([self.u_acct])
        self.assertEqual(result[self.u_acct.id],
                         {"message": "No Roles Data", "check": False})


class TestTitlefilter(RolesTitlesFixtures):

    def _filter(self, title=None, **kwargs):
        return ct_models.Titlefilter.objects.create(
            name="Titles", description="Has title",
            titles=title or self.title1, **kwargs)

    def test_title(self):
        result = self.assert_paths_agree(self._filter())
        self.assertEqual([k for k, v in self.checks(result).items() if v],
                         ["diralt"])
        self.assertEqual(result[self.u_diralt.id]["message"], "diralt 1")
        self.assertEqual(result[self.u_noroles.id]["message"], "")

    def test_other_title(self):
        result = self.assert_paths_agree(self._filter(self.title2))
        self.assertFalse(any(self.checks(result).values()))

    # New behaviour from here on.

    def test_no_roles_data_message(self):
        result = self._filter().audit_filter(self._users())
        for user in (self.u_norolesdata, self.u_noaudit, self.u_nochars):
            self.assertEqual(result[user.id],
                             {"message": "No Roles Data", "check": False},
                             user.username)

    def test_reversed(self):
        result = self.assert_paths_agree(self._filter(reversed_logic=True))
        self.assertEqual(self.checks(result), {
            "dirmain": True, "diralt": False, "acct": True, "noroles": True,
            "norolesdata": False, "noaudit": False, "nochars": False,
            "nomain": True,
        })

    def test_main_only(self):
        result = self.assert_paths_agree(
            self._filter(character_scope="main"))
        self.assertFalse(result[self.u_diralt.id]["check"])

    def test_corp_scope(self):
        _filter = self._filter()
        _filter.corps_filter.add(self.corp1)
        result = self.assert_paths_agree(_filter)
        self.assertFalse(result[self.u_diralt.id]["check"])


class TestRolesTitlesRegistration(TestCase):

    def test_registered_with_secure_groups(self):
        # AA Example App
        from corptools.auth_hooks import filters
        self.assertIn(ct_models.Rolefilter, filters())
        self.assertIn(ct_models.Titlefilter, filters())


class TestMainOnlyMigration(TransactionTestCase):
    """0021 must carry main_only=True over to character_scope="main"."""
    before = [("corptools", "0020_audit_loaded_filters_scope")]
    after = [("corptools", "0021_roles_titles_filters_scope")]

    def migrate(self, target):
        executor = MigrationExecutor(connection)
        executor.loader.build_graph()
        executor.migrate(target)
        return executor.loader.project_state(target).apps

    def tearDown(self):
        # Leave the schema fully migrated for the tests that follow.
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes("corptools"))

    def test_forward_and_back(self):
        apps = self.migrate(self.before)
        Old = apps.get_model("corptools", "Rolefilter")
        main = Old.objects.create(name="main", description="d",
                                  has_director=True, main_only=True)
        every = Old.objects.create(name="all", description="d",
                                   has_director=True, main_only=False)

        apps = self.migrate(self.after)
        New = apps.get_model("corptools", "Rolefilter")
        self.assertEqual(New.objects.get(pk=main.pk).character_scope, "main")
        self.assertEqual(New.objects.get(pk=every.pk).character_scope, "all")
        self.assertFalse(New.objects.get(pk=main.pk).reversed_logic)

        apps = self.migrate(self.before)
        Old = apps.get_model("corptools", "Rolefilter")
        self.assertTrue(Old.objects.get(pk=main.pk).main_only)
        self.assertFalse(Old.objects.get(pk=every.pk).main_only)
