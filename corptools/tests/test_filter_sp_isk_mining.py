# Standard Library
from datetime import timedelta

# Third Party
from eve_sde import models as sde_models

# Django
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, TransactionTestCase
from django.utils import timezone

# Alliance Auth
from allianceauth.tests.auth_utils import AuthUtils

# AA Example App
from corptools import models as ct_models
from corptools.tests.test_filter_skills_assets import OwnershipFixtures

B = 1_000_000_000


class SpIskMiningFixtures(OwnershipFixtures):
    """
    Payload: {"sp": (total, unallocated) or None, "isk": [bounty ticks],
              "ore": units mined, "pulled": update sections pulled}
    or "noaudit". Ore is 16 m3 a unit, mined in high sec.
      big     - main 5.9B+0.2B SP, 2x1.5M bounties, 1000 ore; alt 1B SP
      small   - main 2B SP; alt (corp 2) 2B SP, 1.2M bounty, 10 ore
      zero    - 1M SP, wallet and mining pulled but empty
      nodata  - audit, nothing pulled
      nochars - owns no characters
      nomain  - 7B SP, 2.5M bounty, 500 ore, no main set
    """
    prefix = "sm_"
    ALL = ("wallet", "mining")

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        region = sde_models.Region.objects.create(
            id=99701, name="Region M", description="m")
        const = sde_models.Constellation.objects.create(
            id=99701, name="Const M", region=region)
        cls.system = sde_models.SolarSystem.objects.create(
            id=99701, name="Mine Sys", security_status=0.9, x=1, y=1, z=1,
            security_class="a", constellation=const)
        grp = sde_models.ItemGroup.objects.create(id=99701, name="Ore")
        cls.ore = sde_models.ItemType.objects.create(
            id=99701, name="Veldspar", published=True, group=grp, volume=16)

        cls.u_big = cls._user("big", [
            (701, {"sp": (int(5.9 * B), int(0.2 * B)),
                   "isk": [1_500_000, 1_500_000], "ore": 1000, "pulled": cls.ALL}),
            (701, {"sp": (1 * B, 0), "pulled": cls.ALL})])
        cls.u_small = cls._user("small", [
            (701, {"sp": (2 * B, 0), "pulled": cls.ALL}),
            (702, {"sp": (2 * B, 0), "isk": [1_200_000], "ore": 10,
                   "pulled": cls.ALL})])
        cls.u_zero = cls._user("zero", [
            (701, {"sp": (1_000_000, None), "pulled": cls.ALL})])
        cls.u_nodata = cls._user("nodata", [(701, {"pulled": ()})])
        cls.u_nochars = AuthUtils.create_user("sm_nochars")
        cls.u_nomain = cls._user("nomain", [
            (701, {"sp": (7 * B, 0), "isk": [2_500_000], "ore": 500,
                   "pulled": cls.ALL})], main=False)

        now = timezone.now()
        entry_id = 0
        for char, payload in cls.payloads.values():
            audit = ct_models.CharacterAudit.objects.create(
                character=char,
                update_timestamps={k: now.isoformat() for k in payload["pulled"]})
            if payload.get("sp"):
                total, unallocated = payload["sp"]
                ct_models.SkillTotals.objects.create(
                    character=audit, total_sp=total, unallocated_sp=unallocated)
            for amount in payload.get("isk", []):
                entry_id += 1
                ct_models.CharacterWalletJournalEntry.objects.create(
                    character=audit, date=now - timedelta(days=1),
                    description="bounty", entry_id=entry_id,
                    ref_type="bounty_prizes", amount=amount)
            if payload.get("ore"):
                ct_models.CharacterMiningLedger.objects.create(
                    id=f"sm{char.character_id}", character=audit,
                    date=now.date(), type_name=cls.ore, system=cls.system,
                    quantity=payload["ore"])


class TestHighestSPFilter(SpIskMiningFixtures):

    def _filter(self, **kwargs):
        kwargs.setdefault("sp_cutoff", 5 * B)
        return ct_models.HighestSPFilter.objects.create(
            name="SP", description="SP", **kwargs)

    def test_highest_character(self):
        result = self.assert_paths_agree(self._filter())
        self.assertEqual(self.checks(result), {
            "big": True, "small": False, "zero": False, "nodata": False,
            "nochars": False, "nomain": True})
        self.assertEqual(result[self.u_big.id]["message"], int(6.1 * B))
        self.assertEqual(result[self.u_small.id]["message"], 2 * B)
        self.assertEqual(result[self.u_zero.id]["message"], 1_000_000)

    def test_reversed_with_data(self):
        result = self.assert_paths_agree(self._filter(reversed_logic=True))
        self.assertFalse(result[self.u_big.id]["check"])
        self.assertTrue(result[self.u_small.id]["check"])
        self.assertTrue(result[self.u_zero.id]["check"])

    # New behaviour from here on.

    def test_no_skill_data(self):
        for reversed_logic in (False, True):
            result = self._filter(reversed_logic=reversed_logic).audit_filter(
                self._users())
            for user in (self.u_nodata, self.u_nochars):
                self.assertEqual(
                    result[user.id],
                    {"message": "No Skill Data", "check": False},
                    (user.username, reversed_logic))

    def test_sum_all_characters(self):
        result = self.assert_paths_agree(
            self._filter(sp_cutoff=3 * B, sum_all_characters=True))
        self.assertEqual(result[self.u_small.id],
                         {"message": 4 * B, "check": True})
        self.assertEqual(result[self.u_big.id]["message"], int(7.1 * B))
        # Same cutoff, highest character only: 2B fails.
        result = self._filter(sp_cutoff=3 * B).audit_filter([self.u_small])
        self.assertFalse(result[self.u_small.id]["check"])

    def test_scope(self):
        result = self.assert_paths_agree(self._filter(character_scope="alts"))
        self.assertEqual(result[self.u_big.id], {
                         "message": 1 * B, "check": False})
        _filter = self._filter(sp_cutoff=1_500_000_000)
        _filter.corps_filter.add(self.corp2)
        result = self.assert_paths_agree(_filter)
        self.assertTrue(result[self.u_small.id]["check"])
        self.assertEqual(result[self.u_big.id]["message"], "No Skill Data")


class TestPVEIskFilter(SpIskMiningFixtures):

    def _filter(self, **kwargs):
        kwargs.setdefault("isk_threshold", 2_000_000)
        return ct_models.PVEIskFilter.objects.create(
            name="ISK", description="ISK", stat="ratting", **kwargs)

    def test_threshold(self):
        result = self.assert_paths_agree(self._filter())
        self.assertEqual(self.checks(result), {
            "big": True, "small": False, "zero": False, "nodata": False,
            "nochars": False, "nomain": True})
        self.assertEqual(result[self.u_big.id]["message"], "3,000,000 ISK")
        self.assertEqual(result[self.u_small.id]["message"], "1,200,000 ISK")
        self.assertEqual(result[self.u_zero.id]["message"], "0 ISK")

    def test_reversed_with_data(self):
        result = self.assert_paths_agree(self._filter(reversed_logic=True))
        self.assertFalse(result[self.u_big.id]["check"])
        self.assertTrue(result[self.u_small.id]["check"])
        self.assertTrue(result[self.u_zero.id]["check"])

    def test_zero_threshold_passes_users_with_data(self):
        result = self.assert_paths_agree(self._filter(isk_threshold=0))
        self.assertTrue(result[self.u_zero.id]["check"])

    # New behaviour from here on.

    def test_no_wallet_data(self):
        for threshold, reversed_logic in ((0, False), (2_000_000, True)):
            result = self._filter(
                isk_threshold=threshold, reversed_logic=reversed_logic
            ).audit_filter(self._users())
            for user in (self.u_nodata, self.u_nochars):
                self.assertEqual(
                    result[user.id],
                    {"message": "No Wallet Data", "check": False},
                    (user.username, threshold, reversed_logic))

    def test_scope(self):
        result = self.assert_paths_agree(
            self._filter(isk_threshold=1_000_000, character_scope="main"))
        self.assertEqual(result[self.u_small.id],
                         {"message": "0 ISK", "check": False})
        result = self.assert_paths_agree(
            self._filter(isk_threshold=1_000_000, character_scope="alts"))
        self.assertTrue(result[self.u_small.id]["check"])


class TestMiningFilter(SpIskMiningFixtures):

    def _filter(self, **kwargs):
        kwargs.setdefault("min_volume", 1000)
        return ct_models.MiningFilter.objects.create(
            name="Mining", description="Mining", **kwargs)

    def test_volume(self):
        result = self.assert_paths_agree(self._filter())
        self.assertEqual(self.checks(result), {
            "big": True, "small": False, "zero": False, "nodata": False,
            "nochars": False, "nomain": True})
        self.assertEqual(result[self.u_big.id]["message"], "16,000.0 m3")
        self.assertEqual(result[self.u_small.id]["message"], "160.0 m3")

    def test_reversed_with_data(self):
        result = self.assert_paths_agree(self._filter(reversed_logic=True))
        self.assertFalse(result[self.u_big.id]["check"])
        self.assertTrue(result[self.u_small.id]["check"])
        self.assertTrue(result[self.u_zero.id]["check"])

    def test_security_band_excluded(self):
        result = self.assert_paths_agree(self._filter(include_high_sec=False))
        self.assertFalse(result[self.u_big.id]["check"])

    # New behaviour from here on.

    def test_no_mining_data(self):
        for volume, reversed_logic in ((0, False), (1000, True)):
            result = self._filter(
                min_volume=volume, reversed_logic=reversed_logic
            ).audit_filter(self._users())
            for user in (self.u_nodata, self.u_nochars):
                self.assertEqual(
                    result[user.id],
                    {"message": "No Mining Data", "check": False},
                    (user.username, volume, reversed_logic))

    def test_scope(self):
        _filter = self._filter(min_volume=100)
        _filter.corps_filter.add(self.corp2)
        result = self.assert_paths_agree(_filter)
        self.assertTrue(result[self.u_small.id]["check"])
        self.assertEqual(result[self.u_big.id]["message"], "No Mining Data")


class TestSpIskMiningRegistration(TestCase):

    def test_registered_with_secure_groups(self):
        # AA Example App
        from corptools.auth_hooks import filters
        for model in (ct_models.HighestSPFilter, ct_models.PVEIskFilter,
                      ct_models.MiningFilter):
            self.assertIn(model, filters())


class TestSwapLogicRenameMigration(TransactionTestCase):
    """0024 renames swap_logic to reversed_logic, keeping each row's value."""
    before = [("corptools", "0023_ship_clone_filters_scope")]
    after = [("corptools", "0024_sp_isk_mining_filters_scope")]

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
        Old = apps.get_model("corptools", "HighestSPFilter")
        swapped = Old.objects.create(
            name="s", description="d", swap_logic=True).pk
        plain = Old.objects.create(
            name="p", description="d", swap_logic=False).pk

        apps = self.migrate(self.after)
        New = apps.get_model("corptools", "HighestSPFilter")
        self.assertTrue(New.objects.get(pk=swapped).reversed_logic)
        self.assertFalse(New.objects.get(pk=plain).reversed_logic)
        self.assertEqual(New.objects.get(pk=swapped).character_scope, "all")
        self.assertFalse(New.objects.get(pk=swapped).sum_all_characters)

        apps = self.migrate(self.before)
        Old = apps.get_model("corptools", "HighestSPFilter")
        self.assertTrue(Old.objects.get(pk=swapped).swap_logic)
        self.assertFalse(Old.objects.get(pk=plain).swap_logic)
