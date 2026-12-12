# Standard Library
import datetime
import logging
from collections import defaultdict
from dataclasses import dataclass

# Third Party
from eve_sde.models import (
    Constellation,
    ItemCategory,
    ItemGroup,
    ItemType,
    Region,
    SolarSystem,
)

# Django
from django.contrib.auth.models import User
from django.core.exceptions import ObjectDoesNotExist
from django.core.validators import MinValueValidator
from django.db import models
from django.db.models import F, Max, Min, Sum
from django.utils import timezone
from django.utils.formats import localize
from django.utils.translation import gettext_lazy as _
from django.utils.translation import ngettext_lazy

# Alliance Auth
from allianceauth.authentication.models import CharacterOwnership
from allianceauth.eveonline.models import EveAllianceInfo, EveCorporationInfo

from .. import app_settings, providers
from ..constants.wallet import PVE_GLANCE_STATS
from .assets import CharacterAsset
from .audits import CharacterLocation, CorporationAudit, EveLocation, check_date
from .clones import Clone, JumpClone
from .interactions import CharacterTitle, CorporationHistory
from .mining import CharacterMiningLedger
from .skills import SkillList, SkillTotals
from .wallets import CharacterWalletJournalEntry

logger = logging.getLogger(__name__)


class FilterBase(models.Model):

    name = models.CharField(max_length=500)
    description = models.CharField(max_length=500)

    class Meta:
        abstract = True

    def __str__(self):
        return f"{self.name}: {self.description}"

    def process_filter(self, user: User):
        raise NotImplementedError("Please Create a filter!")


@dataclass(frozen=True)
class FilterResult:
    """One user's outcome. passed=None means there was no data to judge."""
    passed: bool | None
    message: str = ""


class CharacterScope(models.TextChoices):
    ALL = "all", "All characters"
    MAIN = "main", "Main character only"
    ALTS = "alts", "Alts only (exclude main)"


class UserFilterBase(FilterBase):
    """
    Base for filters that judge users, with no character scoping.

    Subclasses implement evaluate(users) and return {user_id: FilterResult}
    using one bulk query, not a query per user. Anyone left out of the
    result, or with passed=None, is "no data" and ALWAYS fails: check is
    False whatever reversed_logic says. reversed_logic only inverts real
    results. A filter where "nothing to check" should pass (eg a user with
    no Directors) must return that as a real FilterResult, not as no data.

    Set required_modules to the app_settings flags the data depends on, eg
    ("CT_CHAR_CONTACTS_MODULE",). The filter is only registered with secure
    groups when they're all on, and reports "Module Disabled" otherwise.

    Use ScopedFilterBase instead when the filter looks across a user's
    characters and admins should be able to narrow which ones.
    """
    no_data_message = "No Data"
    required_modules: tuple[str, ...] = ()

    reversed_logic = models.BooleanField(
        default=False,
        help_text="Invert the result. Users with no data always fail.")

    class Meta:
        abstract = True

    @classmethod
    def is_available(cls) -> bool:
        return all(getattr(app_settings, flag, False)
                   for flag in cls.required_modules)

    def evaluate(self, users) -> dict[int, FilterResult]:
        raise NotImplementedError("Subclasses must implement evaluate()")

    def audit_filter(self, users):
        users = list(users)
        if self.is_available():
            results = self.evaluate(users)
            no_data_message = self.no_data_message
        else:
            results = {}
            no_data_message = "Module Disabled"

        output = {}
        for u in users:
            result = results.get(u.id)
            if result is None or result.passed is None:
                output[u.id] = {
                    "message": (result and result.message) or no_data_message,
                    "check": False}
            else:
                output[u.id] = {
                    "message": result.message,
                    "check": result.passed != self.reversed_logic}
        return output

    def process_field(self, users):
        return self.audit_filter(users)

    def process_filter(self, user: User):
        try:
            return self.audit_filter([user])[user.id]["check"]
        except Exception as e:
            logger.error(e, exc_info=1)
            return False


class ScopedFilterBase(UserFilterBase):
    """
    UserFilterBase plus character scoping: all characters, main only or
    alts only, optionally narrowed to corporations and alliances.

    Subclasses implement evaluate_ownerships(users, ownerships), where
    ownerships is the scoped CharacterOwnership queryset.
    """
    character_scope = models.CharField(
        max_length=4,
        choices=CharacterScope.choices,
        default=CharacterScope.ALL,
        help_text="Which of the user's characters are checked.")
    corps_filter = models.ManyToManyField(
        EveCorporationInfo, related_name="%(app_label)s_%(class)s_scope",
        blank=True,
        help_text="Only check characters in these corporations. Blank for all.")
    alliances_filter = models.ManyToManyField(
        EveAllianceInfo, related_name="%(app_label)s_%(class)s_scope",
        blank=True,
        help_text="Only check characters in these alliances. Blank for all.")

    class Meta:
        abstract = True

    def scoped_ownerships(self, users):
        """CharacterOwnerships for users, narrowed by the scope settings."""
        co = CharacterOwnership.objects.filter(user__in=users)
        main_id = F("user__profile__main_character__character_id")
        if self.character_scope == CharacterScope.MAIN:
            co = co.filter(character__character_id=main_id)
        elif self.character_scope == CharacterScope.ALTS:
            # Without the isnull guard, a NULL main makes the comparison
            # NULL and SQL drops every character, instead of keeping them all.
            co = co.exclude(
                user__profile__main_character__isnull=False,
                character__character_id=main_id)
        if self.pk is None:
            # Unsaved instances (eg built in code by other apps) can't use
            # their M2Ms, and have no corp/alliance scope to apply anyway.
            return co
        corp_ids = list(
            self.corps_filter.values_list("corporation_id", flat=True))
        if corp_ids:
            co = co.filter(character__corporation_id__in=corp_ids)
        alliance_ids = list(
            self.alliances_filter.values_list("alliance_id", flat=True))
        if alliance_ids:
            co = co.filter(character__alliance_id__in=alliance_ids)
        return co

    def evaluate(self, users):
        return self.evaluate_ownerships(users, self.scoped_ownerships(users))

    def evaluate_ownerships(self, users, ownerships) -> dict[int, FilterResult]:
        raise NotImplementedError(
            "Subclasses must implement evaluate_ownerships()")


class FullyLoadedFilter(FilterBase):
    reversed_logic = models.BooleanField(
        default=False, help_text="If set all members WITHOUT audit fully loaded will pass the test.")
    count_message_only = models.BooleanField(default=False)

    class Meta:
        verbose_name = "Smart Filter: Audit Fully Loaded"
        verbose_name_plural = verbose_name

    def process_filter(self, user: User):
        logic = self.reversed_logic
        try:
            character_list = user.character_ownerships.all() \
                .select_related('character', 'character__characteraudit')

            character_count = character_list.filter(
                character__characteraudit__isnull=True).count()
            if character_count == 0:
                valid_audits = 0
                character_cnt = 0
                for c in character_list:
                    if c.character.characteraudit.is_active():
                        valid_audits += 1
                    character_cnt += 1
                if valid_audits == character_cnt:
                    return not logic
                else:
                    return logic
            else:
                return logic
        except Exception as e:
            logger.error(e, exc_info=1)
            return False

    def process_field(self, users):
        return self.audit_filter(users)

    def audit_filter(self, users):
        logic = self.reversed_logic
        co = CharacterOwnership.objects.filter(user__in=users).select_related(
            'user', 'character__characteraudit')
        chars = {}
        for c in co:
            if c.user.id not in chars:
                chars[c.user.id] = []
            try:
                if not c.character.characteraudit.is_active():
                    chars[c.user.id].append(c.character.character_name)
            except ObjectDoesNotExist:
                chars[c.user.id].append(c.character.character_name)

        output = defaultdict(lambda: {"message": "", "check": logic})
        for u in users:
            c = chars.get(u.id, False)
            if c is not False:
                if len(c) > 0:
                    _msg = ", ".join(c)
                    if self.count_message_only:
                        _msg = len(c)
                    output[u.id] = {"message": _msg, "check": logic}
                    continue
                else:
                    output[u.id] = {
                        "message": "All Characters Loaded", "check": not logic}
                    continue
            output[u.id] = {"message": "", "check": logic}
        return output


class UpdateSectionFilter(FilterBase):
    class Meta:
        verbose_name = "Smart Filter: Character Update Section(s) Loaded"
        verbose_name_plural = verbose_name

    sections = models.JSONField(default=list)
    reversed_logic = models.BooleanField(
        default=False,
        help_text="If set all members WITHOUT the selected sections loaded will pass the test.")

    def process_filter(self, user: User):
        try:
            return self.audit_filter([user])[user.id]['check']
        except Exception as e:
            logger.error(e, exc_info=1)
            return False

    def audit_filter(self, users):
        logic = self.reversed_logic
        time_ref = timezone.now() - datetime.timedelta(days=app_settings.CT_CHAR_MAX_INACTIVE_DAYS)

        co = CharacterOwnership.objects.filter(user__in=users).select_related(
            'user', 'character__characteraudit')

        chars = {}  # user_id -> [failing character names]
        seen = set()
        for c in co:
            seen.add(c.user_id)
            chars.setdefault(c.user_id, [])
            try:
                audit = c.character.characteraudit
            except ObjectDoesNotExist:
                chars[c.user_id].append(c.character.character_name)
                continue
            for key in self.sections:
                if not check_date(audit.get_update_time(key), time_ref):
                    chars[c.user_id].append(c.character.character_name)
                    break

        output = defaultdict(lambda: {"message": "", "check": logic})
        for u in users:
            if u.id not in seen:
                output[u.id] = {"message": "No Characters", "check": logic}
                continue
            failing = chars[u.id]
            if failing:
                output[u.id] = {
                    "message": ", ".join(sorted(set(failing))), "check": logic}
            else:
                output[u.id] = {
                    "message": "All Sections Loaded", "check": not logic}
        return output


class DirectorCorpAuditFilter(ScopedFilterBase):
    """
    Every corporation a user holds Director in must be active in Corp Audit:
    a CorporationAudit row exists and every selected section updated within
    max_age_hours. Director status is the last known CharacterRoles data.
    """
    class Meta:
        verbose_name = "Smart Filter: Director's Corps Audited"
        verbose_name_plural = verbose_name

    sections = models.JSONField(
        default=list,
        help_text="Corp Audit sections that must ALL have updated within the window.")
    max_age_hours = models.PositiveIntegerField(
        default=24,
        validators=[MinValueValidator(1)],
        help_text="Maximum hours since a section's last successful update.")
    pass_if_no_director = models.BooleanField(
        default=True,
        help_text="Pass users with no Director characters in scope. This is "
                  "a real result, so reversed_logic inverts it.")

    def _corp_failures(self, corp_ids):
        """corp_id -> failure reason, or None when the corp passes."""
        labels = {key: label for label, key,
                  _ in app_settings.get_corp_update_attributes()}
        time_ref = timezone.now() - datetime.timedelta(hours=self.max_age_hours)
        audits = {
            a.corporation.corporation_id: a
            for a in CorporationAudit.objects.filter(
                corporation__corporation_id__in=corp_ids
            ).select_related("corporation")
        }
        failures = {}
        for cid in corp_ids:
            audit = audits.get(cid)
            if audit is None:
                failures[cid] = "No Audit"
                continue
            stale = []
            for key in self.sections:
                # A missing key always fails, whatever the window size.
                updated = audit.get_update_time(key)
                if updated is None or updated <= time_ref:
                    stale.append(str(labels.get(key, key)))
            failures[cid] = ", ".join(stale) or None
        return failures

    def evaluate_ownerships(self, users, ownerships):
        co = ownerships.filter(
            character__characteraudit__characterroles__director=True)

        user_corps = defaultdict(dict)  # user_id -> {corp_id: corp_name}
        for uid, cid, cname in co.values_list(
                "user_id", "character__corporation_id", "character__corporation_name"):
            user_corps[uid][cid] = cname

        failures = self._corp_failures(
            {cid for corps in user_corps.values() for cid in corps})

        # Having no Directors isn't missing data, it's nothing to check.
        results = {
            u.id: FilterResult(self.pass_if_no_director, "No Director Corps")
            for u in users
        }
        for uid, corps in user_corps.items():
            failing = sorted(
                (name, failures[cid]) for cid, name in corps.items() if failures[cid])
            results[uid] = FilterResult(
                passed=not failing,
                message=", ".join(
                    f"{name} ({reason})" for name, reason in failing
                ) or "All Director Corps Audited")
        return results


class HighestSPFilter(FilterBase):
    sp_cutoff = models.BigIntegerField(default=5000000000)
    swap_logic = models.BooleanField(default=False)

    class Meta:
        verbose_name = "Smart Filter: Highest SP Character"
        verbose_name_plural = f"{verbose_name}"

    def process_filter(self, user: User):
        try:
            return self.audit_filter([user])[user.id]['check']
        except Exception as e:
            logger.error(e, exc_info=1)
            return False

    def audit_filter(self, users):
        co = CharacterOwnership.objects.filter(user__in=users)
        chars = {}
        all_sp = SkillTotals.objects.filter(
            character__character__in=co.values_list('character')
        ).select_related('character__character__character_ownership__user')
    # total_sp = models.BigIntegerField()
    # unallocated_sp = models.IntegerField(null=True, default=None)

        failure = self.swap_logic
        for i in all_sp:
            uid = i.character.character.character_ownership.user.id
            tsp = i.total_sp
            if i.unallocated_sp:
                tsp += i.unallocated_sp

            if uid not in chars:
                chars[uid] = tsp
            elif tsp > chars[uid]:
                chars[uid] = tsp

        output = defaultdict(lambda: {"message": 0, "check": False})
        for u in users:
            c = chars.get(u.id, 0)
            if c < self.sp_cutoff:
                output[u.id] = {"message": c, "check": failure}
                continue
            else:
                output[u.id] = {"message": c, "check": not failure}
                continue
        return output


class TimeInCorpFilter(FilterBase):
    class Meta:
        verbose_name = "Smart Filter: Main's Time in Corp"
        verbose_name_plural = verbose_name

    days_in_corp = models.IntegerField(default=30)

    corp = models.ForeignKey(
        EveCorporationInfo,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        default=None,
        help_text="If set, checks time in this specific corp's most recent stint instead of the "
        "main's current corp. Leave blank to check the main's current corp as before."
    )

    reversed_logic = models.BooleanField(
        default=False,
        help_text="If set all members less than the days in corp will pass the test."
    )

    def process_filter(self, user: User):
        logic = self.reversed_logic
        try:
            main_character = user.profile.main_character.characteraudit

            if self.corp:
                histories = CorporationHistory.objects.filter(
                    character=main_character,
                    corporation_id=self.corp.corporation_id,
                ).order_by('-start_date').first()
            else:
                histories = CorporationHistory.objects.filter(
                    character=main_character
                ).order_by('-start_date').first()

                if main_character.character.corporation_id != histories.corporation_id:
                    return False  # FAIL if history is no god from CCP.

            days = timezone.now() - histories.start_date

            if days.days >= self.days_in_corp:
                return not logic
            else:
                return logic
        except Exception as e:
            # logger.error(e, exc_info=1)
            return False

    def audit_filter(self, users):
        logic = self.reversed_logic
        char_ids = users.values_list("profile__main_character", flat=True)

        if self.corp:
            base_histories = CorporationHistory.objects.filter(
                character__character_id__in=char_ids,
                corporation_id=self.corp.corporation_id,
            )
        else:
            base_histories = CorporationHistory.objects.filter(
                character__character_id__in=char_ids,
            )

        histories = base_histories.values(uid=F("character__character__character_ownership__user_id")).annotate(
            max_id=Max("record_id"),
        )
        # pull the specific histories
        histories = CorporationHistory.objects.filter(
            record_id__in=histories.values_list("max_id", flat=True)
        ).values(
            ccid=F("character__character__corporation_id"),
            rcid=F("corporation_id"),
            uid=F("character__character__character_ownership__user_id"),
            std=F("start_date")
        )

        chars = defaultdict(lambda: {})
        for c in histories:
            if not self.corp and c["ccid"] != c["rcid"]:
                continue  # Skip if not main corp.

            if c['std']:
                days = timezone.now() - c['std']
                days = days.days
            else:
                days = -1
            chars[c['uid']] = {
                "start_date": c["std"],
                "days_in_corp": days
            }

        output = defaultdict(lambda: {"message": "", "check": False})

        for c, char_corp_data in chars.items():
            start_date_localized = localize(char_corp_data["start_date"].date(
            )) if char_corp_data["start_date"] is not None else None
            end_date_localized = None

            if char_corp_data["days_in_corp"] >= self.days_in_corp:
                check = not logic
            else:
                if start_date_localized:
                    end_date_localized = localize(
                        (
                            char_corp_data["start_date"] +
                            datetime.timedelta(days=self.days_in_corp)
                        ).date()
                    )

                check = logic
            if char_corp_data["days_in_corp"] < 0:
                msg = "No Audit"
                check = False
            else:
                msg = (
                    ngettext_lazy(
                        singular=f'{char_corp_data["days_in_corp"]:d} day (Since: {start_date_localized})',
                        plural=f'{char_corp_data["days_in_corp"]:d} days (Since: {start_date_localized})',
                        number=char_corp_data["days_in_corp"],
                    )
                    if not end_date_localized
                    else ngettext_lazy(
                        singular=f'{char_corp_data["days_in_corp"]:d} day (Until: {end_date_localized})',
                        plural=f'{char_corp_data["days_in_corp"]:d} days (Until: {end_date_localized})',
                        number=char_corp_data["days_in_corp"],
                    )
                )
            output[c] = {"message": msg, "check": check}
        return output


class PVEIskFilter(FilterBase):
    class Meta:
        verbose_name = "Smart Filter: PvE ISK Earned"
        verbose_name_plural = verbose_name

    stat = models.CharField(
        max_length=20,
        choices=[(key, key.title()) for key in PVE_GLANCE_STATS],
        default="ratting",
        help_text="Which glances-page PvE stat to check.",
    )
    isk_threshold = models.BigIntegerField(default=0)
    look_back_days = models.IntegerField(default=30)

    reversed_logic = models.BooleanField(
        default=False,
        help_text="If set, members who have earned LESS than the threshold will pass the test."
    )

    def _totals_queryset(self, character_ids):
        stat_def = PVE_GLANCE_STATS[self.stat]
        start_date = timezone.now() - datetime.timedelta(days=self.look_back_days)
        qry = CharacterWalletJournalEntry.objects.filter(
            character__character_id__in=character_ids,
            ref_type__in=stat_def["ref_types"],
            date__gte=start_date,
        )
        if stat_def["first_parties"]:
            qry = qry.filter(first_party_id__in=stat_def["first_parties"])
        if stat_def["minimum_amount"]:
            qry = qry.filter(amount__gte=stat_def["minimum_amount"])
        return qry

    def process_filter(self, user: User):
        logic = self.reversed_logic
        try:
            character_ids = CharacterOwnership.objects.filter(
                user=user).values_list("character_id", flat=True)
            total = self._totals_queryset(character_ids).aggregate(
                total=Sum("amount"))["total"] or 0
            return (total >= self.isk_threshold) != logic
        except Exception as e:
            logger.error(e, exc_info=1)
            return False != logic

    def audit_filter(self, users):
        character_ids = CharacterOwnership.objects.filter(
            user__in=users).values_list("character_id", flat=True)
        totals = self._totals_queryset(character_ids).values(
            uid=F("character__character__character_ownership__user_id")
        ).annotate(total=Sum("amount"))
        by_user = {t["uid"]: t["total"] or 0 for t in totals}

        output = defaultdict(
            lambda: {"message": "", "check": False != self.reversed_logic})
        for u in users:
            total = by_user.get(u.id, 0)
            check = (total >= self.isk_threshold) != self.reversed_logic
            output[u.id] = {"message": f"{total:,.0f} ISK", "check": check}
        return output


class AssetsFilter(FilterBase):
    class Meta:
        verbose_name = "Smart Filter: Assets in Locations"
        verbose_name_plural = verbose_name
    count_message_only = models.BooleanField(default=False)

    types = models.ManyToManyField(
        ItemType,
        blank=True,
        help_text="Filter on Asset Types."
    )
    groups = models.ManyToManyField(
        ItemGroup,
        blank=True,
        help_text="Filter on Asset Groups."
    )
    categories = models.ManyToManyField(
        ItemCategory,
        blank=True,
        help_text="Filter on Asset Categories."
    )

    systems = models.ManyToManyField(
        SolarSystem,
        blank=True,
        help_text="Limit filter to specific systems"
    )
    constellations = models.ManyToManyField(
        Constellation,
        blank=True,
        help_text="Limit filter to specific constellations"
    )
    regions = models.ManyToManyField(
        Region,
        blank=True,
        help_text="Limit filter to specific regions"
    )

    location_flags = models.JSONField(
        default=list,
        blank=True,
        help_text="Limit filter to assets held under specific location flags (e.g. AutoFit for anchored/deployed structures)."
    )

    reversed_logic = models.BooleanField(
        default=False,
        help_text="Negate the value of the filter, i.e. check for absence of assets"
    )

    exclude_main_character = models.BooleanField(
        default=False,
        help_text="If set, each user's main character is ignored - only alts are checked."
    )

    def filter_query(self, users):
        character_list = CharacterOwnership.objects.filter(user__in=users)
        if self.exclude_main_character:
            character_list = character_list.exclude(
                character__character_id=models.F(
                    "user__profile__main_character__character_id")
            )
        types = list(self.types.all())
        groups = list(self.groups.all())
        categories = list(self.categories.all())
        systems = list(self.systems.all())
        constellations = list(self.constellations.all())
        regions = list(self.regions.all())

        character_count = CharacterAsset.objects.filter(
            character__character__in=character_list.values_list('character'))
        output = []

        if types:
            output.append(models.Q(type_name__in=types))

        if groups:
            output.append(models.Q(type_name__group__in=groups))

        if categories:
            output.append(models.Q(type_name__group__category__in=categories))

        if len(output) == 0:
            return CharacterAsset.objects.none()

        query = output.pop()
        for _q in output:
            query |= _q
        character_count = character_count.filter(query)

        output = []

        if systems:
            system_ids = [s.id for s in systems]
            output.append(models.Q(location_name__system__in=systems))
            output.append(models.Q(location_id__in=system_ids))
        if constellations:
            output.append(
                models.Q(location_name__system__constellation__in=constellations))
            output.append(models.Q(location_id__in=SolarSystem.objects.filter(
                constellation__in=constellations).values_list('id', flat=True)))
        if regions:
            output.append(
                models.Q(location_name__system__constellation__region__in=regions))
            output.append(models.Q(location_id__in=SolarSystem.objects.filter(
                constellation__region__in=regions).values_list('id', flat=True)))

        if len(output) > 0:
            query = output.pop()
            for _q in output:
                query |= _q
            character_count = character_count.filter(query)

        if self.location_flags:
            character_count = character_count.filter(
                location_flag__in=self.location_flags)

        return character_count

    def process_filter(self, user: User):
        try:
            co = self.filter_query([user])
            # XOR with self.reversed_logic
            return (co.count() > 0) != self.reversed_logic
        except Exception as e:
            logger.error(e, exc_info=1)
            return False != self.reversed_logic

    def audit_filter(self, users):
        co = self.filter_query(users).values("character__character__character_ownership__user",
                                             "type_name__name", "character__character__character_name")
        chars = defaultdict(dict)
        for c in co:
            uid = c["character__character__character_ownership__user"]
            char_name = c["character__character__character_name"]
            asset_type = c['type_name__name']
            if char_name not in chars[uid]:
                chars[uid][char_name] = []
            chars[uid][char_name].append(asset_type)

        output = defaultdict(
            lambda: {"message": "", "check": False != self.reversed_logic})
        for u in users:
            if len(chars[u.id]) > 0:
                dread_count = 0
                out_message = []
                for char, char_items in chars[u.id].items():
                    dread_count += len(char_items)
                    out_message.append(
                        f"{char}: {', '.join(list(set(char_items)))}")
                if self.count_message_only:
                    output[u.id] = {"message": dread_count,
                                    "check": True != self.reversed_logic}
                else:
                    output[u.id] = {"message": "<br>".join(
                        out_message), "check": True != self.reversed_logic}
            else:
                output[u.id] = {"message": "",
                                "check": False != self.reversed_logic}
        return output


class MiningFilter(FilterBase):
    class Meta:
        verbose_name = "Smart Filter: Mining Yield"
        verbose_name_plural = verbose_name

    # Pochven/Triglavian region id - eve_sde.models.map.POCHVEN_REGION_ID,
    # not re-exported from eve_sde.models, so inlined here.
    _POCHVEN_REGION_ID = 10_000_070

    look_back_days = models.IntegerField(default=30)
    min_volume = models.FloatField(
        default=0,
        help_text="Minimum total m3 mined (quantity x each type's unpackaged volume, across matching "
        "ore/ice/gas types) in the look-back window."
    )

    types = models.ManyToManyField(
        ItemType,
        blank=True,
        help_text="Limit to specific ore/ice/gas types. Leave blank for all types."
    )
    groups = models.ManyToManyField(
        ItemGroup,
        blank=True,
        help_text="Limit to specific ore/ice/gas groups. Leave blank for all groups."
    )

    systems = models.ManyToManyField(
        SolarSystem,
        blank=True,
        help_text="Limit filter to specific systems"
    )
    constellations = models.ManyToManyField(
        Constellation,
        blank=True,
        help_text="Limit filter to specific constellations"
    )
    regions = models.ManyToManyField(
        Region,
        blank=True,
        help_text="Limit filter to specific regions"
    )

    include_high_sec = models.BooleanField(default=True)
    include_low_sec = models.BooleanField(default=True)
    include_null_sec = models.BooleanField(default=True)
    include_w_space = models.BooleanField(default=True)

    reversed_logic = models.BooleanField(
        default=False,
        help_text="If set, members who mined LESS than the threshold will pass the test."
    )

    def _security_status_query(self):
        sec_q = models.Q()
        any_flag = False
        if self.include_high_sec:
            sec_q |= models.Q(system__security_status__gte=0.45)
            any_flag = True
        if self.include_low_sec:
            sec_q |= models.Q(
                system__security_status__gt=0, system__security_status__lt=0.45)
            any_flag = True
        if self.include_w_space:
            sec_q |= models.Q(
                system_id__gte=31_000_000, system_id__lt=32_000_000)
            any_flag = True
        if self.include_null_sec:
            sec_q |= (
                models.Q(system__security_status__lte=0)
                & ~models.Q(system_id__gte=31_000_000, system_id__lt=32_000_000)
                & ~models.Q(system_id__gte=32_000_000, system_id__lt=33_000_000)
                & ~models.Q(system__constellation__region_id=self._POCHVEN_REGION_ID)
            )
            any_flag = True
        return sec_q, any_flag

    def _totals_queryset(self, character_ids):
        start_date = timezone.now() - datetime.timedelta(days=self.look_back_days)
        qry = CharacterMiningLedger.objects.filter(
            character__character_id__in=character_ids,
            date__gte=start_date,
        )

        types = list(self.types.all())
        groups = list(self.groups.all())
        if types or groups:
            q = models.Q()
            if types:
                q |= models.Q(type_name__in=types)
            if groups:
                q |= models.Q(type_name__group__in=groups)
            qry = qry.filter(q)

        systems = list(self.systems.all())
        constellations = list(self.constellations.all())
        regions = list(self.regions.all())
        if systems or constellations or regions:
            q = models.Q()
            if systems:
                q |= models.Q(system__in=systems)
            if constellations:
                q |= models.Q(system__constellation__in=constellations)
            if regions:
                q |= models.Q(system__constellation__region__in=regions)
            qry = qry.filter(q)

        sec_q, any_flag = self._security_status_query()
        if any_flag:
            qry = qry.filter(sec_q)
        else:
            qry = qry.none()

        return qry.annotate(
            volume_yield=F("quantity") * F("type_name__volume")
        )

    def process_filter(self, user: User):
        logic = self.reversed_logic
        try:
            character_ids = CharacterOwnership.objects.filter(
                user=user).values_list("character_id", flat=True)
            total = self._totals_queryset(character_ids).aggregate(
                total=Sum("volume_yield"))["total"] or 0
            return (total >= self.min_volume) != logic
        except Exception as e:
            logger.error(e, exc_info=1)
            return False != logic

    def audit_filter(self, users):
        character_ids = CharacterOwnership.objects.filter(
            user__in=users).values_list("character_id", flat=True)
        totals = self._totals_queryset(character_ids).values(
            uid=F("character__character__character_ownership__user_id")
        ).annotate(total=Sum("volume_yield"))
        by_user = {t["uid"]: t["total"] or 0 for t in totals}

        output = defaultdict(
            lambda: {"message": "", "check": False != self.reversed_logic})
        for u in users:
            total = by_user.get(u.id, 0)
            check = (total >= self.min_volume) != self.reversed_logic
            output[u.id] = {"message": f"{total:,.1f} m3", "check": check}
        return output


class CurrentShipFilter(FilterBase):
    class Meta:
        verbose_name = "Smart Filter: The Current Ship being Flown"
        verbose_name_plural = verbose_name
    count_message_only = models.BooleanField(default=False)

    types = models.ManyToManyField(
        ItemType,
        blank=True,
        help_text="Filter on Ship Types."
    )
    groups = models.ManyToManyField(
        ItemGroup,
        blank=True,
        help_text="Filter on Ship Groups."
    )

    systems = models.ManyToManyField(
        SolarSystem,
        blank=True,
        help_text="Limit filter to specific systems"
    )
    constellations = models.ManyToManyField(
        Constellation,
        blank=True,
        help_text="Limit filter to specific constellations"
    )
    regions = models.ManyToManyField(
        Region,
        blank=True,
        help_text="Limit filter to specific regions"
    )

    def filter_query(self, users):
        character_list = CharacterOwnership.objects.filter(user__in=users)
        types = list(self.types.all())
        groups = list(self.groups.all())
        systems = list(self.systems.all())
        constellations = list(self.constellations.all())
        regions = list(self.regions.all())

        character_count = CharacterLocation.objects.filter(
            character__character__in=character_list.values_list('character'))
        output = []

        if types:
            output.append(models.Q(current_ship__in=types))

        if groups:
            output.append(models.Q(current_ship__group__in=groups))

        if len(output) == 0:
            return CharacterLocation.objects.none()

        query = output.pop()
        for _q in output:
            query |= _q
        character_count = character_count.filter(query)

        output = []

        if systems:
            system_ids = [s.id for s in systems]
            output.append(models.Q(current_location__system__in=systems))
            output.append(
                models.Q(current_location__location_id__in=system_ids))
        if constellations:
            output.append(
                models.Q(current_location__system__constellation__in=constellations))
            output.append(models.Q(
                current_location__location_id__in=SolarSystem.objects.filter(
                    constellation__in=constellations
                ).values_list('id', flat=True)
            ))
        if regions:
            output.append(
                models.Q(current_location__system__constellation__region__in=regions))
            output.append(models.Q(
                current_location__location_id__in=SolarSystem.objects.filter(
                    constellation__region__in=regions
                ).values_list('id', flat=True)
            ))

        if len(output) > 0:
            query = output.pop()
            for _q in output:
                query |= _q
            character_count = character_count.filter(query)
        return character_count

    def process_filter(self, user: User):
        try:
            co = self.filter_query([user])
            if co.count() > 0:
                return True
            else:
                return False
        except Exception as e:
            logger.error(e, exc_info=1)
            return False

    def audit_filter(self, users):
        co = self.filter_query(
            users
        ).values(
            "character__character__character_ownership__user",
            "character__character__character_name",
            "current_ship_name"
        )
        chars = defaultdict(dict)
        for c in co:
            uid = c["character__character__character_ownership__user"]
            char_name = c["character__character__character_name"]
            ship_type = c['current_ship_name']
            if char_name not in chars[uid]:
                chars[uid][char_name] = []
            chars[uid][char_name].append(ship_type)

        output = defaultdict(lambda: {"message": "", "check": False})
        for u in users:
            if len(chars[u.id]) > 0:
                ship_count = 0
                out_message = []
                for char, char_items in chars[u.id].items():
                    ship_count += len(char_items)
                    out_message.append(
                        f"{char}: {', '.join(list(set(char_items)))}")
                if self.count_message_only:
                    output[u.id] = {"message": ship_count, "check": True}
                else:
                    output[u.id] = {"message": "<br>".join(
                        out_message), "check": True}
            else:
                output[u.id] = {"message": "", "check": False}
        return output


class Skillfilter(FilterBase):
    class Meta:
        verbose_name = "Smart Filter: Skill list checks"
        verbose_name_plural = verbose_name

    count_message_only = models.BooleanField(default=False)

    required_skill_lists = models.ManyToManyField(SkillList, blank=True)
    single_req_skill_lists = models.ManyToManyField(
        SkillList, blank=True, related_name="single_req")

    exclude_main_character = models.BooleanField(
        default=False,
        help_text="If set, each user's main character is ignored - only alts are checked."
    )

    def process_filter(self, user: User):
        try:  # avatar 11567
            # Evaluate each list once - they used to be re-queried by every
            # .count() below, on every user checked.
            skill_lists = list(self.required_skill_lists.all())
            req_one = list(self.single_req_skill_lists.all())
            if not skill_lists and not req_one:
                return False
            skills_list = providers.skills.get_and_cache_user(user.id)

            skill_list_base = {}
            for skl in skill_lists:
                skill_list_base[skl.name] = {}
                skill_list_base[skl.name]['pass'] = False

            if req_one:
                skill_list_single = {}
                for skl in req_one:
                    skill_list_single[skl.name] = {}
                    skill_list_single[skl.name]['pass'] = False

            skill_tables = skills_list.get("skills_list")

            main_id = None
            if self.exclude_main_character:
                main_char = getattr(user.profile, "main_character", None)
                main_id = main_char.character_id if main_char else None

            for char in skill_tables:
                if main_id and skill_tables[char].get("character_id") == main_id:
                    continue
                for d_name, d_list in skill_list_base.items():
                    if len(skill_tables[char]["doctrines"][d_name]) == 1:
                        skill_list_base[d_name]['pass'] = True
            if req_one:
                single_pass = False
                for char in skill_tables:
                    if main_id and skill_tables[char].get("character_id") == main_id:
                        continue
                    for d_name, d_list in skill_list_single.items():
                        if len(skill_tables[char]["doctrines"][d_name]) == 1:
                            single_pass = True
                            break

            result = True
            for skill_list, skills_result in skill_list_base.items():
                result = result and skills_result['pass']
            if req_one:
                return result and single_pass
            else:
                return result

        except Exception as e:
            logger.error(e, exc_info=1)
            return False

    def audit_filter(self, users):
        output = defaultdict(lambda: {"message": "No Data", "check": False})
        accounts = providers.skills.get_and_cache_users(users)

        skill_lists = list(self.required_skill_lists.all())
        req_one = list(self.single_req_skill_lists.all())
        if not skill_lists and not req_one:
            return output

        main_ids = {}
        if self.exclude_main_character:
            main_ids = dict(
                User.objects.filter(id__in=accounts.keys()).values_list(
                    "id", "profile__main_character__character_id")
            )

        for uid, u in accounts.items():
            message = []
            main_id = main_ids.get(uid)

            skill_list_base = {skl.name: {'pass': False}
                               for skl in skill_lists}
            skill_list_single = {skl.name: {'pass': False} for skl in req_one}

            try:
                skill_tables = u['data'].get("skills_list")

                for char in skill_tables:
                    if main_id and skill_tables[char].get("character_id") == main_id:
                        continue
                    for d_name, d_list in skill_list_base.items():
                        if len(skill_tables[char]["doctrines"][d_name]) == 1:
                            skill_list_base[d_name]['pass'] = True
                            message.append(f"{char}: {d_name}")

                single_pass = False
                if req_one:
                    for char in skill_tables:
                        if main_id and skill_tables[char].get("character_id") == main_id:
                            continue
                        for d_name in skill_list_single:
                            if len(skill_tables[char]["doctrines"][d_name]) == 1:
                                single_pass = True
                                message.append(f"{char}: {d_name}")
                                break

                result = True
                for skill_list, skills_result in skill_list_base.items():
                    result = result and skills_result['pass']
                _msg = "<br>".join(message)
                if self.count_message_only:
                    _msg = len(message)
                if req_one:
                    output[uid] = {
                        'check': result and single_pass, 'message': _msg}
                else:
                    output[uid] = {'check': result, 'message': _msg}
            except KeyError:
                pass

        return output


class Rolefilter(FilterBase):
    class Meta:
        verbose_name = "Smart Filter: Corporate Role checks"
        verbose_name_plural = verbose_name

    has_director = models.BooleanField(default=False)
    has_accountant = models.BooleanField(default=False)
    has_station_manager = models.BooleanField(default=False)
    has_personnel_manager = models.BooleanField(default=False)

    main_only = models.BooleanField(default=False)

    corps_filter = models.ManyToManyField(
        EveCorporationInfo, related_name='audit_role_filters', blank=True)

    alliances_filter = models.ManyToManyField(
        EveAllianceInfo, related_name='audit_role_filters', blank=True)

    def process_filter(self, user: User):
        try:
            characters = user.character_ownerships.all()
            queries = []
            if self.main_only:
                characters = characters.filter(
                    character__character_id=user.profile.main_character.character_id)
            if self.corps_filter.all().count():
                characters = characters.filter(
                    character__corporation_id__in=self.corps_filter.all().values_list("corporation_id", flat=True))
            if self.alliances_filter.all().count():
                characters = characters.filter(
                    character__alliance_id__in=self.alliances_filter.all().values_list("alliance_id", flat=True))
            if self.has_director:
                _q = models.Q(
                    character__characteraudit__characterroles__director=True)
                queries.append(_q)
            if self.has_accountant:
                _q = models.Q(
                    character__characteraudit__characterroles__accountant=True)
                queries.append(_q)
            if self.has_station_manager:
                _q = models.Q(
                    character__characteraudit__characterroles__station_manager=True)
                queries.append(_q)
            if self.has_personnel_manager:
                _q = models.Q(
                    character__characteraudit__characterroles__personnel_manager=True)
                queries.append(_q)
            if not queries:
                return False
            query = queries.pop()
            for q in queries:
                query |= q
            if characters.filter(query).exists():
                return True
            else:
                return False
        except Exception as e:
            logger.error(e, exc_info=1)
            return False

    def audit_filter(self, users):

        co = CharacterOwnership.objects.filter(user__in=users)
        queries = []
        if self.main_only:
            co = co.filter(character__character_id=models.F(
                "user__profile__main_character__character_id"))
        if self.corps_filter.all().count():
            co = co.filter(
                character__corporation_id__in=self.corps_filter.all().values_list("corporation_id", flat=True))
        if self.alliances_filter.all().count():
            co = co.filter(
                character__alliance_id__in=self.alliances_filter.all().values_list("alliance_id", flat=True))
        if self.has_director:
            _q = models.Q(
                character__characteraudit__characterroles__director=True)
            queries.append(_q)
        if self.has_accountant:
            _q = models.Q(
                character__characteraudit__characterroles__accountant=True)
            queries.append(_q)
        if self.has_station_manager:
            _q = models.Q(
                character__characteraudit__characterroles__station_manager=True)
            queries.append(_q)
        if self.has_personnel_manager:
            _q = models.Q(
                character__characteraudit__characterroles__personnel_manager=True)
            queries.append(_q)

        if queries:
            query = queries.pop()
            for q in queries:
                query |= q
            co = co.filter(query)
        else:
            co = co.none()

        co = co.select_related('user', 'character')

        chars = {}
        for c in co:
            if c.user.id not in chars:
                chars[c.user.id] = []
            chars[c.user.id].append(c.character.character_name)

        output = defaultdict(lambda: {"message": "", "check": False})
        for u in users:
            c = chars.get(u.id, False)
            if c is not False:
                if len(c) > 0:
                    output[u.id] = {"message": ", ".join(c), "check": True}
                    continue
                else:
                    output[u.id] = {"message": "", "check": False}
                    continue
            output[u.id] = {"message": "", "check": False}
        return output


class Titlefilter(FilterBase):
    class Meta:
        verbose_name = "Smart Filter: Corporate Title checks"
        verbose_name_plural = verbose_name

    titles = models.ForeignKey(
        CharacterTitle, on_delete=models.CASCADE)

    def process_filter(self, user: User):
        try:
            characters = user.character_ownerships.all()

            if characters.filter(character__characteraudit__characterroles__titles__in=[self.titles]).exists():
                return True
            else:
                return False
        except Exception as e:
            logger.error(e, exc_info=1)
            return False

    def audit_filter(self, users):
        co = CharacterOwnership.objects.filter(
            user__in=users,
            character__characteraudit__characterroles__titles__in=[self.titles]
        ).select_related('user', 'character')

        chars = {}
        for c in co:
            if c.user.id not in chars:
                chars[c.user.id] = []
            chars[c.user.id].append(c.character.character_name)

        output = defaultdict(lambda: {"message": "", "check": False})
        for u in users:
            c = chars.get(u.id, False)
            if c is not False:
                if len(c) > 0:
                    output[u.id] = {"message": ", ".join(c), "check": True}
                    continue
                else:
                    output[u.id] = {"message": "", "check": False}
                    continue
            output[u.id] = {"message": "", "check": False}
        return output


class LastLoginfilter(FilterBase):
    class Meta:
        verbose_name = "Smart Filter: Last Login Check"
        verbose_name_plural = verbose_name

    days_since_login = models.IntegerField(
        default=30,
        help_text="Days since last login of any Character in the accounts before failing the filter.")

    no_data_pass = models.BooleanField(
        default=False,
        blank=True,
        help_text="If there is no data (No Valid Corp Token) for a characters account then should this filter automatically pass.")

    main_corp_only = models.BooleanField(
        default=False,
        blank=True,
        help_text="Only check characters in main's corporation.")

    def process_filter(self, user: User):
        try:
            check = self.audit_filter([user])

            if check[user.id]['check']:
                return True
            else:
                return False
        except Exception as e:
            logger.error(e, exc_info=1)
            return False

    def audit_filter(self, users):
        valid_logins = timezone.now(
        ) - datetime.timedelta(days=app_settings.CT_CHAR_MAX_INACTIVE_DAYS)
        co = CharacterOwnership.objects.filter(user__in=users, character__characteraudit__update_timestamps__login__gte=valid_logins.isoformat()).select_related(
            "character__characteraudit", "character", "user__profile__main_character")

        chars = {}
        for c in co:
            if self.main_corp_only:
                if c.character.corporation_id != c.user.profile.main_character.corporation_id:
                    continue  # Skip this character

            if c.user_id not in chars:
                chars[c.user_id] = []

            if c.character.characteraudit.last_known_login:  # Login as Logoff in not always accurate
                chars[c.user_id].append(
                    # Login as Logoff in not always accurate
                    c.character.characteraudit.last_known_login)

        output = defaultdict(
            lambda: {"message": "No Data", "check": self.no_data_pass})
        for u in users:
            c = chars.get(u.id, False)
            if c is not False and len(c):
                max_date = max(c)
                string_date = max_date.strftime("%Y/%m/%d")
                days_since = (timezone.now() - max_date).days
                output[u.id] = {"message": f"{string_date} - {days_since} Days Ago",
                                "check": False if days_since > self.days_since_login else True}
                continue
        return output


class HomeStationFilter(FilterBase):
    class Meta:
        verbose_name = "Smart Filter: Home Station (Death Clone)"
        verbose_name_plural = verbose_name

    evelocation = models.ManyToManyField(
        EveLocation,
        blank=True,
        help_text="Limit filter to specific Structures",
    )

    def filter_query(self, users):
        character_list = CharacterOwnership.objects.filter(user__in=users)
        evelocation = list(self.evelocation.all())

        if not evelocation:
            return Clone.objects.none()

        character_count = Clone.objects.filter(
            character__character__in=character_list.values_list('character'))

        query = models.Q(location_name__in=evelocation) | models.Q(
            location_id__in=[el.location_id for el in evelocation]
        )
        character_count = character_count.filter(query)
        return character_count

    def process_filter(self, user: User):
        try:
            co = self.filter_query([user])
            if co.count() > 0:
                return True
            else:
                return False
        except Exception as e:
            # logger.exception(e)
            return False

    def audit_filter(self, users):
        co = list(
            self.filter_query(users).values(
                "character__character__character_ownership__user",
                "character__character__character_name", "location_id"
            )
        )
        location_ids = {c['location_id'] for c in co}
        eve_locations = {
            el.location_id: el.location_name
            for el in EveLocation.objects.filter(location_id__in=location_ids)
        }
        chars = defaultdict(dict)
        for c in co:
            uid = c["character__character__character_ownership__user"]
            char_name = c["character__character__character_name"]
            # No FK between Clone.location_id and EveLocation, so we prefetch manually above
            clone_location = eve_locations.get(
                c['location_id'], str(c['location_id']))
            if char_name not in chars[uid]:
                chars[uid][char_name] = []
            chars[uid][char_name].append(clone_location)

        output = defaultdict(lambda: {"message": "", "check": False})
        for u in users:
            if len(chars[u.id]) > 0:
                ship_count = 0
                out_message = []
                for char, char_items in chars[u.id].items():
                    ship_count += len(char_items)
                    out_message.append(
                        f"{char}: {', '.join(list(set(char_items)))}")
                    output[u.id] = {"message": "<br>".join(
                        out_message), "check": True}
            else:
                output[u.id] = {"message": "", "check": False}
        return output


class JumpCloneFilter(FilterBase):
    class Meta:
        verbose_name = "Smart Filter: Jump Clone"
        verbose_name_plural = verbose_name

    evelocation = models.ManyToManyField(
        EveLocation, blank=True, help_text="Limit filter to specific Structures")

    def filter_query(self, users):
        character_list = CharacterOwnership.objects.filter(user__in=users)
        evelocation = list(self.evelocation.all())

        if not evelocation:
            return JumpClone.objects.none()

        character_count = JumpClone.objects.filter(
            character__character__in=character_list.values_list('character'))

        query = models.Q(location_name__in=evelocation) | models.Q(
            location_id__in=[el.location_id for el in evelocation]
        )
        character_count = character_count.filter(query)
        return character_count

    def process_filter(self, user: User):
        try:
            co = self.filter_query([user])
            if co.count() > 0:
                return True
            else:
                return False
        except Exception as e:
            logger.exception(e)
            return False

    def audit_filter(self, users):
        co = list(
            self.filter_query(users).values(
                "character__character__character_ownership__user",
                "character__character__character_name", "location_id"
            )
        )
        location_ids = {c['location_id'] for c in co}
        eve_locations = {
            el.location_id: el.location_name
            for el in EveLocation.objects.filter(location_id__in=location_ids)
        }
        chars = defaultdict(dict)
        for c in co:
            uid = c["character__character__character_ownership__user"]
            char_name = c["character__character__character_name"]
            # No FK between JumpClone.location_id and EveLocation, so we prefetch manually above
            clone_location = eve_locations.get(
                c['location_id'], str(c['location_id']))
            if char_name not in chars[uid]:
                chars[uid][char_name] = []
            chars[uid][char_name].append(clone_location)

        output = defaultdict(lambda: {"message": "", "check": False})
        for u in users:
            if len(chars[u.id]) > 0:
                ship_count = 0
                out_message = []
                for char, char_items in chars[u.id].items():
                    ship_count += len(char_items)
                    out_message.append(
                        f"{char}: {', '.join(list(set(char_items)))}")
                    output[u.id] = {"message": "<br>".join(
                        out_message), "check": True}
            else:
                output[u.id] = {"message": "", "check": False}
        return output


class CharacterAgeFilter(FilterBase):
    class Meta:
        verbose_name = "Smart Filter: Character Age Filter"
        verbose_name_plural = verbose_name

    min_age = models.IntegerField(default=30)

    reversed_logic = models.BooleanField(
        default=False,
        help_text="If set all user with age less than the min_max_age will pass the test."
    )

    def process_filter(self, user: User):
        logic = self.reversed_logic
        try:
            main_character = user.profile.main_character.characteraudit
            histories = CorporationHistory.objects.filter(
                character=main_character).order_by('start_date').first()

            days = timezone.now() - histories.start_date
            if days.days >= self.min_age:
                return not logic
            else:
                return logic
        except Exception as e:
            # logger.error(e, exc_info=1)
            return False

    def audit_filter(self, users):
        logic = self.reversed_logic
        co = users.annotate(
            min_timestamp=Min(
                'profile__main_character__characteraudit__corporationhistory__start_date'
            )
        ).values("id", "min_timestamp")

        chars = defaultdict(lambda: {})
        for c in co:
            if c['min_timestamp']:
                days = timezone.now() - c['min_timestamp']
                days = days.days
            else:
                days = -1
            chars[c['id']] = {
                "start_date": c["min_timestamp"],
                "age": days
            }

        output = defaultdict(lambda: {"message": "", "check": False})

        for c, char_corp_data in chars.items():
            start_date_localized = localize(char_corp_data["start_date"].date(
            )) if char_corp_data["start_date"] is not None else None
            end_date_localized = None

            if char_corp_data["age"] >= self.min_age:
                check = not logic
            else:
                if start_date_localized:
                    end_date_localized = localize(
                        (
                            char_corp_data["start_date"] +
                            datetime.timedelta(days=self.min_age)
                        ).date()
                    )

                check = logic
            if char_corp_data["age"] < 0:
                msg = "No Audit"
                check = False
            else:
                msg = (
                    ngettext_lazy(
                        singular=f'{char_corp_data["age"]:d} day old (Since: {start_date_localized})',
                        plural=f'{char_corp_data["age"]:d} days old (Since: {start_date_localized})',
                        number=char_corp_data["age"],
                    )
                    if not end_date_localized
                    else ngettext_lazy(
                        singular=f'{char_corp_data["age"]:d} day old (Until: {end_date_localized})',
                        plural=f'{char_corp_data["age"]:d} days old (Until: {end_date_localized})',
                        number=char_corp_data["age"],
                    )
                )
            output[c] = {"message": msg, "check": check}
        return output
