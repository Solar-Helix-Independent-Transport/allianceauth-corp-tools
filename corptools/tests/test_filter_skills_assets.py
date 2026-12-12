# Standard Library
from unittest.mock import patch

# Third Party
from eve_sde import models as sde_models

# Django
from django.contrib.auth.models import User
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, TransactionTestCase
from django.utils import timezone

# Alliance Auth
from allianceauth.authentication.models import CharacterOwnership
from allianceauth.eveonline.models import EveCharacter, EveCorporationInfo
from allianceauth.tests.auth_utils import AuthUtils

# AA Example App
from corptools import models as ct_models
from corptools import providers

PASS = {"_meta": {}}               # every skill in the list trained
FAIL = {"_meta": {}, "Skill": 5}   # a required skill missing


class OwnershipFixtures(TestCase):
    """Builds users from [(corp_id, payload)], first character the main."""
    prefix = ""

    @classmethod
    def setUpTestData(cls):
        cls.corp1 = EveCorporationInfo.objects.create(
            corporation_id=701, corporation_name="Corp One",
            corporation_ticker="ONE", member_count=1)
        cls.corp2 = EveCorporationInfo.objects.create(
            corporation_id=702, corporation_name="Corp Two",
            corporation_ticker="TWO", member_count=1)
        cls._next_id = 7000
        cls.payloads = {}  # character_id -> payload

    @classmethod
    def _user(cls, name, chars, main=True):
        user = AuthUtils.create_user(f"{cls.prefix}{name}")
        for i, (cid, payload) in enumerate(chars):
            corp = cls.corp1 if cid == 701 else cls.corp2
            cls._next_id += 1
            char = EveCharacter.objects.create(
                character_id=cls._next_id, character_name=f"{name} {i}",
                corporation_id=cid, corporation_name=corp.corporation_name,
                corporation_ticker=corp.corporation_ticker)
            CharacterOwnership.objects.create(
                user=user, character=char,
                owner_hash=f"{cls.prefix}{cls._next_id}")
            if i == 0 and main:
                user.profile.main_character = char
                user.profile.save()
            cls.payloads[char.character_id] = (char, payload)
        return user

    def _users(self):
        return User.objects.filter(username__startswith=self.prefix)

    def assert_paths_agree(self, _filter):
        """secure groups (process_filter) and auth reports must match."""
        bulk = _filter.audit_filter(self._users())
        for user in self._users():
            self.assertEqual(_filter.process_filter(user),
                             bulk[user.id]["check"], user.username)
        return bulk

    def checks(self, result):
        names = dict(self._users().values_list("id", "username"))
        return {names[uid][len(self.prefix):]: r["check"]
                for uid, r in result.items() if uid in names}


class SkillFixtures(OwnershipFixtures):
    """
    Payload = {skill list name: PASS/FAIL}, or None for no skill data.
      both      - main passes L1, alt (corp 2) passes L2
      mainl1    - main passes L1, alt fails everything
      altl1     - main fails everything, alt passes L1
      fails     - one character, fails everything
      noskills  - characters but no skill data at all
      nochars   - owns no characters
      nomain    - passes L1, no main set
    """
    prefix = "sk_"

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.l1 = ct_models.SkillList.objects.create(
            name="L1", skill_list='{"Skill 1":"5"}')
        cls.l2 = ct_models.SkillList.objects.create(
            name="L2", skill_list='{"Skill 2":"1"}')
        ok, bad = {"L1": PASS, "L2": FAIL}, {"L1": FAIL, "L2": FAIL}
        cls.u_both = cls._user(
            "both", [(701, ok), (702, {"L1": FAIL, "L2": PASS})])
        cls.u_mainl1 = cls._user("mainl1", [(701, ok), (701, bad)])
        cls.u_altl1 = cls._user("altl1", [(701, bad), (702, ok)])
        cls.u_fails = cls._user("fails", [(701, bad)])
        cls.u_noskills = cls._user("noskills", [(701, None)])
        cls.u_nochars = AuthUtils.create_user("sk_nochars")
        cls.u_nomain = cls._user("nomain", [(701, ok)], main=False)

    def setUp(self):
        # Stand-in for the skills cache, in the shape it really returns.
        def account(user_id):
            tables = {}
            for char_id in CharacterOwnership.objects.filter(
                    user_id=user_id).values_list("character__character_id", flat=True):
                char, doctrines = self.payloads[char_id]
                if doctrines is not None:
                    tables[char.character_name] = {
                        "character_id": char_id, "doctrines": doctrines}
            return {"doctrines": "hash", "skills_list": tables}

        def get_users(users):
            return {u: {"chars": [], "data": account(u)}
                    for u in CharacterOwnership.objects.filter(
                        user__in=users).values_list("user_id", flat=True)}

        for name, fake in (("get_and_cache_users", get_users),
                           ("get_and_cache_user", account)):
            p = patch.object(providers.skills, name, side_effect=fake)
            p.start()
            self.addCleanup(p.stop)


class TestSkillfilter(SkillFixtures):

    def _filter(self, required=(), single=(), **kwargs):
        _filter = ct_models.Skillfilter.objects.create(
            name="Skills", description="Has skills", **kwargs)
        _filter.required_skill_lists.add(*required)
        _filter.single_req_skill_lists.add(*single)
        return _filter

    def test_required_one_list(self):
        result = self.assert_paths_agree(self._filter([self.l1]))
        self.assertEqual(self.checks(result), {
            "both": True, "mainl1": True, "altl1": True, "fails": False,
            "noskills": False, "nochars": False, "nomain": True})
        self.assertEqual(result[self.u_both.id]["message"], "both 0: L1")
        self.assertEqual(result[self.u_fails.id]["message"], "")
        self.assertEqual(result[self.u_nochars.id]["message"], "No Data")

    def test_required_lists_can_be_met_by_different_characters(self):
        result = self.assert_paths_agree(self._filter([self.l1, self.l2]))
        self.assertEqual([k for k, v in self.checks(result).items() if v],
                         ["both"])
        self.assertEqual(result[self.u_both.id]["message"],
                         "both 0: L1<br>both 1: L2")

    def test_single_required(self):
        result = self.assert_paths_agree(
            self._filter(single=[self.l1, self.l2]))
        self.assertEqual(self.checks(result), {
            "both": True, "mainl1": True, "altl1": True, "fails": False,
            "noskills": False, "nochars": False, "nomain": True})

    def test_required_and_single(self):
        result = self.assert_paths_agree(
            self._filter([self.l1], single=[self.l2]))
        self.assertEqual([k for k, v in self.checks(result).items() if v],
                         ["both"])

    def test_count_message_only(self):
        result = self._filter([self.l1, self.l2],
                              count_message_only=True).audit_filter(self._users())
        self.assertEqual(result[self.u_both.id], {"message": 2, "check": True})

    def test_alts_only(self):
        result = self.assert_paths_agree(
            self._filter([self.l1], character_scope="alts"))
        self.assertFalse(result[self.u_mainl1.id]["check"])
        self.assertTrue(result[self.u_altl1.id]["check"])
        # No main, so every character counts as an alt.
        self.assertTrue(result[self.u_nomain.id]["check"])

    def test_unconfigured_fails(self):
        result = self.assert_paths_agree(self._filter())
        self.assertFalse(any(self.checks(result).values()))
        self.assertEqual(result[self.u_both.id]["message"], "No Data")

    # New behaviour from here on.

    def test_main_only(self):
        result = self.assert_paths_agree(
            self._filter([self.l1], character_scope="main"))
        self.assertTrue(result[self.u_mainl1.id]["check"])
        self.assertFalse(result[self.u_altl1.id]["check"])

    def test_corp_scope(self):
        _filter = self._filter([self.l1])
        _filter.corps_filter.add(self.corp2)
        result = self.assert_paths_agree(_filter)
        self.assertTrue(result[self.u_altl1.id]["check"])
        self.assertFalse(result[self.u_both.id]["check"])
        # Nothing in corp 2: no data.
        self.assertEqual(result[self.u_mainl1.id],
                         {"message": "No Data", "check": False})

    def test_no_skill_data_is_no_data(self):
        result = self._filter([self.l1]).audit_filter(self._users())
        self.assertEqual(result[self.u_noskills.id],
                         {"message": "No Data", "check": False})

    def test_reversed(self):
        result = self.assert_paths_agree(
            self._filter([self.l1], reversed_logic=True))
        self.assertEqual(self.checks(result), {
            "both": False, "mainl1": False, "altl1": False, "fails": True,
            # No skill data always fails, even reversed.
            "noskills": False, "nochars": False, "nomain": False})

    def test_reversed_unconfigured_still_fails(self):
        result = self._filter(reversed_logic=True).audit_filter(self._users())
        self.assertFalse(any(self.checks(result).values()))


class AssetFixtures(OwnershipFixtures):
    """
    Payload = list of asset type ids, or None for assets never pulled, or
    "noaudit" for no CharacterAudit.
      dread     - main owns a Dread
      altdread  - main owns a Frigate, alt (corp 2) owns a Dread
      frig      - main owns only a Frigate
      empty     - assets pulled, owns nothing
      notpulled - audit, but assets never pulled
      noaudit   - no audit
      nochars   - owns no characters
      nomain    - owns a Dread, no main set
    """
    prefix = "as_"

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cat = sde_models.ItemCategory.objects.create(id=9901, name="Ships")
        grp = sde_models.ItemGroup.objects.create(
            id=9901, name="Capitals", category=cat)
        cls.dread = sde_models.ItemType.objects.create(
            id=99001, name="Dread", published=True, group=grp)
        cls.frig = sde_models.ItemType.objects.create(
            id=99002, name="Frigate", published=True, group=grp)

        cls.u_dread = cls._user("dread", [(701, [99001, 99001])])
        cls.u_altdread = cls._user(
            "altdread", [(701, [99002]), (702, [99001])])
        cls.u_frig = cls._user("frig", [(701, [99002])])
        cls.u_empty = cls._user("empty", [(701, [])])
        cls.u_notpulled = cls._user("notpulled", [(701, None)])
        cls.u_noaudit = cls._user("noaudit", [(701, "noaudit")])
        cls.u_nochars = AuthUtils.create_user("as_nochars")
        cls.u_nomain = cls._user("nomain", [(701, [99001])], main=False)

        types = {99001: cls.dread, 99002: cls.frig}
        for char, payload in cls.payloads.values():
            if payload == "noaudit":
                continue
            timestamps = {} if payload is None else {
                "assets": timezone.now().isoformat()}
            audit = ct_models.CharacterAudit.objects.create(
                character=char, update_timestamps=timestamps)
            for i, type_id in enumerate(payload or []):
                ct_models.CharacterAsset.objects.create(
                    character=audit, item_id=char.character_id * 10 + i,
                    location_flag="Hangar", location_id=1,
                    location_type="station", quantity=1, singleton=True,
                    type_id=type_id, type_name=types[type_id])


class TestAssetsFilter(AssetFixtures):

    def _filter(self, types=None, **kwargs):
        _filter = ct_models.AssetsFilter.objects.create(
            name="Assets", description="Has assets", **kwargs)
        _filter.types.add(*(types if types is not None else [self.dread]))
        return _filter

    def test_has_type(self):
        result = self.assert_paths_agree(self._filter())
        self.assertEqual(self.checks(result), {
            "dread": True, "altdread": True, "frig": False, "empty": False,
            "notpulled": False, "noaudit": False, "nochars": False,
            "nomain": True})
        self.assertEqual(result[self.u_altdread.id]["message"],
                         "altdread 1: Dread")
        self.assertEqual(result[self.u_frig.id]["message"], "")

    def test_message_lists_each_type_once_per_character(self):
        result = self._filter([self.dread, self.frig]).audit_filter(
            [self.u_dread, self.u_altdread])
        self.assertEqual(result[self.u_dread.id]["message"], "dread 0: Dread")
        self.assertEqual(
            sorted(result[self.u_altdread.id]["message"].split("<br>")),
            ["altdread 0: Frigate", "altdread 1: Dread"])

    def test_count_message_only_counts_assets(self):
        result = self._filter(count_message_only=True).audit_filter(
            [self.u_dread])
        self.assertEqual(result[self.u_dread.id], {
                         "message": 2, "check": True})

    def test_exclude_main(self):
        result = self.assert_paths_agree(self._filter(character_scope="alts"))
        self.assertFalse(result[self.u_dread.id]["check"])
        self.assertTrue(result[self.u_altdread.id]["check"])

    def test_reversed_with_asset_data(self):
        result = self.assert_paths_agree(self._filter(reversed_logic=True))
        self.assertFalse(result[self.u_dread.id]["check"])
        self.assertFalse(result[self.u_altdread.id]["check"])
        self.assertTrue(result[self.u_frig.id]["check"])
        self.assertTrue(result[self.u_empty.id]["check"])

    def test_unconfigured_fails(self):
        result = self.assert_paths_agree(self._filter(types=[]))
        self.assertFalse(any(self.checks(result).values()))

    # New behaviour from here on.

    def test_alts_only_without_main_checks_every_character(self):
        # exclude_main_character used to drop every character here.
        result = self.assert_paths_agree(self._filter(character_scope="alts"))
        self.assertTrue(result[self.u_nomain.id]["check"])

    def test_no_asset_data_message(self):
        result = self._filter().audit_filter(self._users())
        for user in (self.u_notpulled, self.u_noaudit, self.u_nochars):
            self.assertEqual(result[user.id],
                             {"message": "No Asset Data", "check": False},
                             user.username)

    def test_reversed_never_passes_no_asset_data(self):
        result = self.assert_paths_agree(self._filter(reversed_logic=True))
        for user in (self.u_notpulled, self.u_noaudit, self.u_nochars):
            self.assertFalse(result[user.id]["check"], user.username)

    def test_reversed_unconfigured_fails(self):
        result = self.assert_paths_agree(
            self._filter(types=[], reversed_logic=True))
        self.assertFalse(any(self.checks(result).values()))

    def test_reversed_error_fails(self):
        _filter = self._filter(reversed_logic=True)
        with patch.object(ct_models.CharacterAsset.objects, "filter",
                          side_effect=RuntimeError("boom")):
            self.assertFalse(_filter.process_filter(self.u_frig))

    def test_main_only_and_corp_scope(self):
        result = self.assert_paths_agree(self._filter(character_scope="main"))
        self.assertFalse(result[self.u_altdread.id]["check"])

        _filter = self._filter()
        _filter.corps_filter.add(self.corp2)
        result = self.assert_paths_agree(_filter)
        self.assertTrue(result[self.u_altdread.id]["check"])
        self.assertEqual(result[self.u_dread.id],
                         {"message": "No Asset Data", "check": False})


class TestSkillsAssetsRegistration(TestCase):

    def test_registered_with_secure_groups(self):
        # AA Example App
        from corptools.auth_hooks import filters
        self.assertIn(ct_models.Skillfilter, filters())
        self.assertIn(ct_models.AssetsFilter, filters())


class TestExcludeMainMigration(TransactionTestCase):
    """0022 must carry exclude_main_character=True over to "alts"."""
    before = [("corptools", "0021_roles_titles_filters_scope")]
    after = [("corptools", "0022_skills_assets_filters_scope")]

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
        rows = {}
        for name in ("AssetsFilter", "Skillfilter"):
            Old = apps.get_model("corptools", name)
            rows[name] = (
                Old.objects.create(name="alts", description="d",
                                   exclude_main_character=True).pk,
                Old.objects.create(name="all", description="d",
                                   exclude_main_character=False).pk,
            )

        apps = self.migrate(self.after)
        for name, (alts, every) in rows.items():
            New = apps.get_model("corptools", name)
            self.assertEqual(New.objects.get(
                pk=alts).character_scope, "alts", name)
            self.assertEqual(New.objects.get(
                pk=every).character_scope, "all", name)

        apps = self.migrate(self.before)
        for name, (alts, every) in rows.items():
            Old = apps.get_model("corptools", name)
            self.assertTrue(Old.objects.get(
                pk=alts).exclude_main_character, name)
            self.assertFalse(Old.objects.get(
                pk=every).exclude_main_character, name)
