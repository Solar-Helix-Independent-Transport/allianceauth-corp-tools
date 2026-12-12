# Third Party
from eve_sde import models as sde_models

# Django
from django.test import TestCase
from django.utils import timezone

# AA Example App
from corptools import models as ct_models
from corptools.tests.test_filter_skills_assets import OwnershipFixtures


class ShipCloneFixtures(OwnershipFixtures):
    """
    Payload: {"ship": type id, "at": location, "home": location,
              "jumps": [locations]}, None for audit with nothing pulled,
    "noaudit" for no CharacterAudit. Pulled sections get timestamps.
      dread     - main flying a Dread at Station A, home A, jump clone B
      altdread  - main in a Frigate at B, alt (corp 2) in a Dread at B,
                  alt's home is B
      frig      - main in a Frigate at A, home B, no jump clones
      notpulled - audit, nothing pulled
      noaudit   - no audit
      nochars   - owns no characters
      nomain    - Dread at A, home A, no main set
    """
    prefix = "sc_"

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        region = sde_models.Region.objects.create(
            id=99801, name="Region X", description="x")
        const = sde_models.Constellation.objects.create(
            id=99801, name="Const X", region=region)
        cls.sys_a = sde_models.SolarSystem.objects.create(
            id=99801, name="Sys A", security_status=0.5, x=1, y=1, z=1,
            security_class="b", constellation=const)
        cls.sys_b = sde_models.SolarSystem.objects.create(
            id=99802, name="Sys B", security_status=0.5, x=1, y=1, z=1,
            security_class="b", constellation=const)
        cls.loc_a = ct_models.EveLocation.objects.create(
            location_id=99801001, location_name="Station A", system=cls.sys_a)
        cls.loc_b = ct_models.EveLocation.objects.create(
            location_id=99802001, location_name="Station B", system=cls.sys_b)

        grp = sde_models.ItemGroup.objects.create(id=99801, name="Ships")
        cls.dread = sde_models.ItemType.objects.create(
            id=99811, name="Dread", published=True, group=grp)
        cls.frig = sde_models.ItemType.objects.create(
            id=99812, name="Frigate", published=True, group=grp)

        a, b = cls.loc_a, cls.loc_b
        cls.u_dread = cls._user("dread", [
            (701, {"ship": cls.dread, "at": a, "home": a, "jumps": [b]})])
        cls.u_altdread = cls._user("altdread", [
            (701, {"ship": cls.frig, "at": b, "home": a, "jumps": []}),
            (702, {"ship": cls.dread, "at": b, "home": b, "jumps": []})])
        cls.u_frig = cls._user("frig", [
            (701, {"ship": cls.frig, "at": a, "home": b, "jumps": []})])
        cls.u_notpulled = cls._user("notpulled", [(701, None)])
        cls.u_noaudit = cls._user("noaudit", [(701, "noaudit")])
        cls.u_nochars = cls._nochars()
        cls.u_nomain = cls._user("nomain", [
            (701, {"ship": cls.dread, "at": a, "home": a, "jumps": []})],
            main=False)

        now = timezone.now().isoformat()
        for char, payload in cls.payloads.values():
            if payload == "noaudit":
                continue
            stamps = {} if payload is None else {"location": now, "clones": now}
            audit = ct_models.CharacterAudit.objects.create(
                character=char, update_timestamps=stamps)
            if payload is None:
                continue
            ct_models.CharacterLocation.objects.create(
                character=audit, current_location=payload["at"],
                current_ship=payload["ship"],
                current_ship_name=f"{char.character_name}'s {payload['ship'].name}")
            ct_models.Clone.objects.create(
                character=audit, location_id=payload["home"].location_id,
                location_name=payload["home"], location_type="station")
            for loc in payload["jumps"]:
                ct_models.JumpClone.objects.create(
                    character=audit, location_id=loc.location_id,
                    location_name=loc, location_type="station")

    @classmethod
    def _nochars(cls):
        # Alliance Auth
        from allianceauth.tests.auth_utils import AuthUtils
        return AuthUtils.create_user("sc_nochars")


class TestCurrentShipFilter(ShipCloneFixtures):

    def _filter(self, types=None, systems=(), **kwargs):
        _filter = ct_models.CurrentShipFilter.objects.create(
            name="Ship", description="Flying", **kwargs)
        _filter.types.add(*(types if types is not None else [self.dread]))
        _filter.systems.add(*systems)
        return _filter

    def test_flying_type(self):
        result = self.assert_paths_agree(self._filter())
        self.assertEqual(self.checks(result), {
            "dread": True, "altdread": True, "frig": False,
            "notpulled": False, "noaudit": False, "nochars": False,
            "nomain": True})
        self.assertEqual(result[self.u_altdread.id]["message"],
                         "altdread 1: altdread 1's Dread")
        self.assertEqual(result[self.u_frig.id]["message"], "")

    def test_by_group_and_system(self):
        _filter = ct_models.CurrentShipFilter.objects.create(
            name="Ship", description="Flying")
        _filter.groups.add(self.dread.group)
        _filter.systems.add(self.sys_b)
        result = self.assert_paths_agree(_filter)
        self.assertEqual([k for k, v in self.checks(result).items() if v],
                         ["altdread"])

    def test_count_message_only(self):
        result = self._filter([self.dread, self.frig],
                              count_message_only=True).audit_filter(
            [self.u_altdread])
        self.assertEqual(result[self.u_altdread.id],
                         {"message": 2, "check": True})

    def test_unconfigured_fails(self):
        result = self.assert_paths_agree(self._filter(types=[]))
        self.assertFalse(any(self.checks(result).values()))

    # New behaviour from here on.

    def test_no_location_data(self):
        result = self._filter().audit_filter(self._users())
        for user in (self.u_notpulled, self.u_noaudit, self.u_nochars):
            self.assertEqual(result[user.id],
                             {"message": "No Location Data", "check": False},
                             user.username)

    def test_reversed(self):
        result = self.assert_paths_agree(self._filter(reversed_logic=True))
        self.assertEqual(self.checks(result), {
            "dread": False, "altdread": False, "frig": True,
            "notpulled": False, "noaudit": False, "nochars": False,
            "nomain": False})

    def test_scope(self):
        result = self.assert_paths_agree(self._filter(character_scope="main"))
        self.assertFalse(result[self.u_altdread.id]["check"])
        result = self.assert_paths_agree(self._filter(character_scope="alts"))
        self.assertFalse(result[self.u_dread.id]["check"])
        self.assertTrue(result[self.u_altdread.id]["check"])


class TestHomeStationFilter(ShipCloneFixtures):

    def _filter(self, locations=None, **kwargs):
        _filter = ct_models.HomeStationFilter.objects.create(
            name="Home", description="Home station", **kwargs)
        _filter.evelocation.add(
            *(locations if locations is not None else [self.loc_a]))
        return _filter

    def test_home_at(self):
        result = self.assert_paths_agree(self._filter())
        self.assertEqual(self.checks(result), {
            "dread": True, "altdread": True, "frig": False,
            "notpulled": False, "noaudit": False, "nochars": False,
            "nomain": True})
        self.assertEqual(result[self.u_altdread.id]["message"],
                         "altdread 0: Station A")

    def test_unconfigured_fails(self):
        result = self.assert_paths_agree(self._filter(locations=[]))
        self.assertFalse(any(self.checks(result).values()))

    # New behaviour from here on.

    def test_no_clone_data(self):
        result = self._filter().audit_filter(self._users())
        for user in (self.u_notpulled, self.u_noaudit, self.u_nochars):
            self.assertEqual(result[user.id],
                             {"message": "No Clone Data", "check": False},
                             user.username)

    def test_reversed(self):
        result = self.assert_paths_agree(self._filter(reversed_logic=True))
        self.assertEqual(self.checks(result), {
            "dread": False, "altdread": False, "frig": True,
            "notpulled": False, "noaudit": False, "nochars": False,
            "nomain": False})

    def test_alts_only(self):
        result = self.assert_paths_agree(
            self._filter([self.loc_b], character_scope="alts"))
        self.assertTrue(result[self.u_altdread.id]["check"])
        self.assertFalse(result[self.u_frig.id]["check"])


class TestJumpCloneFilter(ShipCloneFixtures):

    def _filter(self, locations=None, **kwargs):
        _filter = ct_models.JumpCloneFilter.objects.create(
            name="Jump", description="Jump clone", **kwargs)
        _filter.evelocation.add(
            *(locations if locations is not None else [self.loc_b]))
        return _filter

    def test_jump_clone_at(self):
        result = self.assert_paths_agree(self._filter())
        self.assertEqual([k for k, v in self.checks(result).items() if v],
                         ["dread"])
        self.assertEqual(result[self.u_dread.id]["message"],
                         "dread 0: Station B")

    def test_unconfigured_fails(self):
        result = self.assert_paths_agree(self._filter(locations=[]))
        self.assertFalse(any(self.checks(result).values()))

    # New behaviour from here on.

    def test_no_clone_data(self):
        result = self._filter().audit_filter(self._users())
        self.assertEqual(result[self.u_notpulled.id],
                         {"message": "No Clone Data", "check": False})
        # Clones pulled but no jump clones there: a real result.
        self.assertEqual(result[self.u_frig.id], {
                         "message": "", "check": False})

    def test_reversed(self):
        result = self.assert_paths_agree(self._filter(reversed_logic=True))
        self.assertEqual(self.checks(result), {
            "dread": False, "altdread": True, "frig": True,
            "notpulled": False, "noaudit": False, "nochars": False,
            "nomain": True})

    def test_corp_scope(self):
        _filter = self._filter()
        _filter.corps_filter.add(self.corp2)
        result = self.assert_paths_agree(_filter)
        self.assertEqual(result[self.u_dread.id],
                         {"message": "No Clone Data", "check": False})


class TestShipClonesRegistration(TestCase):

    def test_registered_with_secure_groups(self):
        # AA Example App
        from corptools.auth_hooks import filters
        for model in (ct_models.CurrentShipFilter,
                      ct_models.HomeStationFilter,
                      ct_models.JumpCloneFilter):
            self.assertIn(model, filters())
