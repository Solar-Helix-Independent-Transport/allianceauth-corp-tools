"""
Corporation doctrine matrix (corp/{corporation_id}/doctrines).

The corp-manager tier decides which corporations can be opened, the HR
permissions decide which members are listed - the same split as the rest of
the corp pages that show character data.
"""
# Standard Library
import json

# Third Party
from eve_sde import models as sde_models

# Django
from django.core.cache import cache

# Alliance Auth
from allianceauth.authentication.models import CharacterOwnership
from allianceauth.tests.auth_utils import AuthUtils

# AA Example App
from corptools import models as ct_models
from corptools.api.corporation.doctrines import _doctrine_rank

from . import CorptoolsTestCase

_URL = "/audit/api/corp/{cid}/doctrines"
_MENU_URL = "/audit/api/corp/menu"


class TestCorpDoctrineMatrix(CorptoolsTestCase):

    def setUp(self):
        super().setUp()
        cache.clear()
        group = sde_models.ItemGroup.objects.create(id=960, name="Gunnery")
        attr = sde_models.DogmaAttribute.objects.create(
            id=275, name="skillTimeConstant")
        self.gunnery = sde_models.ItemType.objects.create(
            id=960, name="Gunnery", published=True, group=group)
        self.sharp = sde_models.ItemType.objects.create(
            id=961, name="Sharpshooter", published=True, group=group)
        for t in (self.gunnery, self.sharp):
            sde_models.TypeDogma.objects.create(
                item_type=t, dogma_attribute=attr, value=1.0)

        # a second member of corp1, so the HR filter has someone to hide
        self.char11 = self.create_char(11, "character.name11", corp=self.corp1)
        self.ca11 = ct_models.CharacterAudit.objects.create(character=self.char11)
        self.user5 = AuthUtils.create_user("User5")
        self.user5.profile.main_character = self.char11
        CharacterOwnership.objects.create(
            user=self.user5, character=self.char11, owner_hash="matrix11")
        self.user5.profile.save()
        self.doctrine = ct_models.SkillList.objects.create(
            name="Doctrine", order_weight=1,
            skill_list=json.dumps({"Gunnery": 4, "Sharpshooter": 2}))
        ct_models.SkillList.objects.create(
            name="Hidden", show_on_audit=False,
            skill_list=json.dumps({"Gunnery": 1}))
        # char1 (user1's main) misses Sharpshooter, char2 (user1's alt)
        # has everything - the cell should show char2
        self._skill(self.ca1, self.gunnery, 4)
        self._skill(self.ca1, self.sharp, 1)
        ct_models.SkillQueue.objects.create(
            character=self.ca1, finish_level=2, queue_position=0,
            skill_id=self.sharp.id, skill_name=self.sharp)
        self._skill(self.ca2, self.gunnery, 5)
        self._skill(self.ca2, self.sharp, 3)
        # user5 misses Gunnery
        self._skill(self.ca11, self.gunnery, 2)
        self._skill(self.ca11, self.sharp, 2)

    def tearDown(self):
        cache.clear()

    @staticmethod
    def _skill(audit, item, level, trained=None):
        ct_models.Skill.objects.create(
            character=audit, skill_id=item.id, skill_name=item,
            active_skill_level=level, skillpoints_in_skill=1000 * level,
            trained_skill_level=trained if trained is not None else level)

    def _get(self, user, cid=123):
        self.client.force_login(user)
        return self.client.get(_URL.format(cid=cid))

    def _members(self, resp):
        return {m["character"]["character_id"]: m for m in resp.json()["members"]}

    # -- permissions ---------------------------------------------------

    def test_no_perms_returns_403(self):
        self.assertEqual(self._get(self.user1).status_code, 403)

    def test_hr_perm_alone_returns_403(self):
        self.user1.user_permissions.add(self.view_corp_permission)
        self.assertEqual(self._get(self.user1).status_code, 403)

    def test_corp_not_visible_returns_403(self):
        self.user1.user_permissions.add(
            self.own_corp_manager, self.view_corp_permission)
        self.assertEqual(self._get(self.user1, cid=2).status_code, 403)

    def test_manager_without_hr_lists_only_own_account(self):
        self.user1.user_permissions.add(self.own_corp_manager)
        resp = self._get(self.user1)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(set(self._members(resp)), {1})

    def test_manager_with_hr_lists_corp_members(self):
        self.user1.user_permissions.add(
            self.own_corp_manager, self.view_corp_permission)
        resp = self._get(self.user1)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(set(self._members(resp)), {1, 11})

    def test_corporation_id_zero_is_own_corp(self):
        self.user1.user_permissions.add(self.own_corp_manager)
        resp = self._get(self.user1, cid=0)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["corporation"]["corporation_id"], 123)

    def test_hidden_main_is_not_shown(self):
        # user5's main is in corp1, an alt in corp2: with corp_hr in corp2
        # only, the alt is visible but the main is not
        alt = self.create_char(12, "character.name12", corp=self.corp2)
        ct_models.CharacterAudit.objects.create(character=alt)
        CharacterOwnership.objects.create(
            user=self.user5, character=alt, owner_hash="matrix12")
        self.user2.user_permissions.add(
            self.global_corp_manager, self.view_corp_permission)
        members = self._members(self._get(self.user2))
        self.assertNotIn(11, members)
        self.assertIn(12, members)
        self.assertEqual(
            [c["character_id"] for c in members[12]["characters"]], [12])

    # -- content -------------------------------------------------------

    def test_only_doctrines_shown_on_audit(self):
        self.user1.user_permissions.add(self.own_corp_manager)
        data = self._get(self.user1).json()
        self.assertEqual(data["doctrines"], ["Doctrine"])
        for m in data["members"]:
            self.assertNotIn("Hidden", m["doctrines"])

    def test_cell_uses_best_character(self):
        self.user1.user_permissions.add(self.own_corp_manager)
        member = self._members(self._get(self.user1))[1]
        cell = member["doctrines"]["Doctrine"]
        self.assertEqual(cell["character_id"], 2)
        self.assertEqual(list(cell["skill_reqs"]), ["_meta"])
        self.assertEqual(cell["skills"], {})
        self.assertEqual(
            {c["character_id"] for c in member["characters"]}, {1, 2})

    def test_cell_carries_missing_skills_only(self):
        self.user1.user_permissions.add(
            self.own_corp_manager, self.view_corp_permission)
        cell = self._members(self._get(self.user1))[11]["doctrines"]["Doctrine"]
        self.assertEqual(cell["character_id"], 11)
        self.assertEqual(cell["skill_reqs"]["Gunnery"], 4)
        self.assertNotIn("Sharpshooter", cell["skill_reqs"])
        self.assertEqual(
            cell["skills"],
            {"Gunnery": {"active_level": 2, "trained_level": 2}})
        self.assertEqual(cell["queue"], {})

    def test_hidden_characters_are_not_used(self):
        # char2 is the better character - without it the cell falls back
        # to char1, with Sharpshooter missing and queued
        ct_models.CharacterAudit.objects.filter(pk=self.ca2.pk).delete()
        self.user1.user_permissions.add(self.own_corp_manager)
        cell = self._members(self._get(self.user1))[1]["doctrines"]["Doctrine"]
        self.assertEqual(cell["character_id"], 1)
        self.assertEqual(cell["queue"], {"Sharpshooter": 2})

    # -- menu ----------------------------------------------------------

    def _menu_links(self, user):
        self.client.force_login(user)
        out = set()
        for cat in self.client.get(_MENU_URL).json():
            for link in cat.get("links") or []:
                out.add(link["link"])
        return out

    def test_menu_needs_manager_and_hr(self):
        self.user1.user_permissions.add(self.own_corp_manager)
        self.assertNotIn("doctrines", self._menu_links(self.user1))
        self.user1.user_permissions.add(self.view_corp_permission)
        self.user1 = type(self.user1).objects.get(pk=self.user1.pk)
        self.assertIn("doctrines", self._menu_links(self.user1))

    def test_menu_hr_alone_has_no_link(self):
        self.user1.user_permissions.add(self.view_all_permission)
        self.assertNotIn("doctrines", self._menu_links(self.user1))


class TestDoctrineRank(CorptoolsTestCase):

    def test_passed_beats_alpha_beats_failed(self):
        meta = {"_meta": {"total_sp": 100, "trained_sp": 50}}
        passed = _doctrine_rank(dict(meta), {})
        alpha = _doctrine_rank(
            {**meta, "Gunnery": 4},
            {"Gunnery": {"active_level": 3, "trained_level": 4}})
        failed = _doctrine_rank(
            {"_meta": {"total_sp": 100, "trained_sp": 99}, "Gunnery": 4},
            {"Gunnery": {"active_level": 3, "trained_level": 3}})
        self.assertGreater(passed, alpha)
        self.assertGreater(alpha, failed)

    def test_more_trained_sp_wins_among_failed(self):
        low = _doctrine_rank(
            {"_meta": {"total_sp": 100, "trained_sp": 10}, "Gunnery": 4}, {})
        high = _doctrine_rank(
            {"_meta": {"total_sp": 100, "trained_sp": 90}, "Gunnery": 4}, {})
        self.assertGreater(high, low)
