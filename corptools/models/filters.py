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
from .audits import (
    CharacterAudit,
    CharacterLocation,
    CorporationAudit,
    EveLocation,
    check_date,
)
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

    def no_data_check(self) -> bool:
        """
        The check given to users with no data. Always False, as no data
        always fails. LastLoginfilter is the one deliberate exception.
        """
        return False

    def audit_filter(self, users):
        users = list(users)
        if self.is_available():
            results = self.evaluate(users)
            no_data_message = self.no_data_message
        else:
            results = {}
            no_data_message = "Module Disabled"

        # A defaultdict, as the filters always returned: callers looking up
        # a user who wasn't passed in get the no data result, not a KeyError.
        no_data_check = self.no_data_check()
        output = defaultdict(
            lambda: {"message": no_data_message, "check": no_data_check})
        for u in users:
            result = results.get(u.id)
            if result is None or result.passed is None:
                output[u.id] = {
                    "message": (result and result.message) or no_data_message,
                    "check": self.no_data_check()}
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


class FullyLoadedFilter(ScopedFilterBase):
    """
    Every character in scope has an active CharacterAudit. Users with no
    characters in scope have no data and always fail.
    """
    no_data_message = "No Characters"

    reversed_logic = models.BooleanField(
        default=False,
        help_text="If set all members WITHOUT audit fully loaded will pass "
                  "the test. Users with no characters always fail.")
    count_message_only = models.BooleanField(default=False)

    class Meta:
        verbose_name = "Smart Filter: Audit Fully Loaded"
        verbose_name_plural = verbose_name

    def evaluate_ownerships(self, users, ownerships):
        # Same for every character, so work them out once.
        check_keys = CharacterAudit.active_check_keys()
        time_ref = CharacterAudit.active_time_ref()

        failing = defaultdict(list)  # user_id -> [character names]
        for c in ownerships.select_related("character__characteraudit"):
            failing[c.user_id]  # Seen, even if nothing fails.
            try:
                if c.character.characteraudit.is_active(check_keys, time_ref):
                    continue
            except ObjectDoesNotExist:
                pass
            failing[c.user_id].append(c.character.character_name)

        results = {}
        for uid, names in failing.items():
            if not names:
                results[uid] = FilterResult(True, "All Characters Loaded")
            else:
                results[uid] = FilterResult(
                    False,
                    len(names) if self.count_message_only else ", ".join(names))
        return results


class UpdateSectionFilter(ScopedFilterBase):
    """
    Every character in scope has an audit, with each selected section
    updated within CT_CHAR_MAX_INACTIVE_DAYS. Users with no characters in
    scope have no data and always fail.
    """
    class Meta:
        verbose_name = "Smart Filter: Character Update Section(s) Loaded"
        verbose_name_plural = verbose_name

    no_data_message = "No Characters"

    sections = models.JSONField(default=list)
    reversed_logic = models.BooleanField(
        default=False,
        help_text="If set all members WITHOUT the selected sections loaded "
                  "will pass the test. Users with no characters always fail.")

    def evaluate_ownerships(self, users, ownerships):
        time_ref = timezone.now() - datetime.timedelta(
            days=app_settings.CT_CHAR_MAX_INACTIVE_DAYS)

        failing = defaultdict(set)  # user_id -> {character names}
        for c in ownerships.select_related("character__characteraudit"):
            failing[c.user_id]  # Seen, even if nothing fails.
            try:
                audit = c.character.characteraudit
            except ObjectDoesNotExist:
                failing[c.user_id].add(c.character.character_name)
                continue
            for key in self.sections:
                if not check_date(audit.get_update_time(key), time_ref):
                    failing[c.user_id].add(c.character.character_name)
                    break

        return {
            uid: FilterResult(False, ", ".join(sorted(names))) if names
            else FilterResult(True, "All Sections Loaded")
            for uid, names in failing.items()
        }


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


class _CharacterTotalFilter(ScopedFilterBase):
    """
    Shared logic for "a per-user total of the in-scope characters meets a
    threshold" filters. Subclasses implement totals() and threshold(), and
    set data_section to the update_timestamps key showing the data was
    pulled. Users with no total and nothing pulled have no data, so always
    fail, even reversed.
    """
    data_section = ""

    class Meta:
        abstract = True

    def totals(self, ownerships) -> dict:
        """{user_id: total} for users with anything to total."""
        raise NotImplementedError

    def threshold(self):
        raise NotImplementedError

    def format_total(self, total):
        return total

    def evaluate_ownerships(self, users, ownerships):
        totals = self.totals(ownerships)
        has_data = set(totals)
        if self.data_section:
            has_data |= set(ownerships.filter(**{
                "character__characteraudit__update_timestamps__has_key":
                    self.data_section,
            }).values_list("user_id", flat=True))
        return {
            uid: FilterResult(totals.get(uid, 0) >= self.threshold(),
                              self.format_total(totals.get(uid, 0)))
            for uid in has_data
        }


class HighestSPFilter(_CharacterTotalFilter):
    """
    The user's highest SP in-scope character (or all in-scope characters
    added together) has at least sp_cutoff SP, unallocated included.
    """
    no_data_message = "No Skill Data"

    sp_cutoff = models.BigIntegerField(default=5000000000)
    sum_all_characters = models.BooleanField(
        default=False,
        help_text="Add up every in-scope character's SP instead of using "
                  "the highest single character.")
    reversed_logic = models.BooleanField(
        default=False,
        help_text="If set, members BELOW the cutoff pass. Users with no "
                  "skill data always fail.")

    class Meta:
        verbose_name = "Smart Filter: Highest SP Character"
        verbose_name_plural = f"{verbose_name}"

    def threshold(self):
        return self.sp_cutoff

    def totals(self, ownerships):
        totals = {}
        for uid, total_sp, unallocated in SkillTotals.objects.filter(
            character__character__in=ownerships.values_list("character")
        ).values_list(
            "character__character__character_ownership__user_id",
            "total_sp", "unallocated_sp",
        ):
            sp = total_sp + (unallocated or 0)
            if self.sum_all_characters:
                totals[uid] = totals.get(uid, 0) + sp
            else:
                totals[uid] = max(totals.get(uid, 0), sp)
        return totals


class CorporationHistoryFilter(ScopedFilterBase):
    """
    Any in-scope character has a stint in one of the listed corporations
    that overlaps the last look_back_days (0 for ever). A stint runs until
    the character's next stint starts; the latest stint is the current one.
    Users with no corp history for any in-scope character have no data.
    """
    class Meta:
        verbose_name = "Smart Filter: Corporation History"
        verbose_name_plural = verbose_name

    no_data_message = "No Corp History"

    corporations = models.ManyToManyField(
        EveCorporationInfo,
        related_name="corptools_corp_history_filters",
        blank=True,
        help_text="Pass characters who have been in any of these corporations.")
    look_back_days = models.PositiveIntegerField(
        default=0,
        help_text="Only count membership overlapping the last N days. "
                  "0 for any time.")
    include_current = models.BooleanField(
        default=True,
        help_text="Count a character's current corporation, not just past "
                  "ones.")

    def evaluate_ownerships(self, users, ownerships):
        if self.pk is None:
            return {}  # Unsaved: no corporations to look for.
        corp_ids = set(self.corporations.values_list(
            "corporation_id", flat=True))
        if not corp_ids:
            return {}  # Nothing to look for: no data, so everyone fails.

        stints = defaultdict(list)  # audit id -> [stint rows]
        owners = {}  # audit id -> (user_id, character name)
        for uid, audit_id, char_name, corp_id, corp_name, start, record_id in (
            CorporationHistory.objects.filter(
                character__character__in=ownerships.values_list("character")
            ).values_list(
                "character__character__character_ownership__user_id",
                "character_id",
                "character__character__character_name",
                "corporation_id",
                "corporation_name__name",
                "start_date",
                "record_id",
            )
        ):
            owners[audit_id] = (uid, char_name)
            stints[audit_id].append((start, record_id, corp_id, corp_name))

        window_start = None
        if self.look_back_days:
            window_start = timezone.now() - datetime.timedelta(
                days=self.look_back_days)

        has_data = set()
        found = defaultdict(list)  # user_id -> [(char, start, line)]
        for audit_id, rows in stints.items():
            uid, char_name = owners[audit_id]
            has_data.add(uid)
            rows.sort(key=lambda r: (r[0], r[1]))
            for i, (start, _, corp_id, corp_name) in enumerate(rows):
                end = rows[i + 1][0] if i + 1 < len(rows) else None
                if corp_id not in corp_ids:
                    continue
                if end is None and not self.include_current:
                    continue
                if window_start and end is not None and end <= window_start:
                    continue  # Left before the window began.
                ended = end.date().isoformat() if end else "now"
                found[uid].append((
                    char_name, start,
                    f"{char_name}: {corp_name or corp_id} "
                    f"({start.date().isoformat()} \u2192 {ended})"))

        results = {uid: FilterResult(False, "") for uid in has_data}
        for uid, lines in found.items():
            results[uid] = FilterResult(
                True, "<br>".join(line for _, _, line in sorted(lines)))
        return results


class TimeInCorpFilter(UserFilterBase):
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

    no_data_message = "No Corp History"

    def evaluate(self, users):
        """
        The main's latest stint (highest record_id) in its current corp, or
        in self.corp if set. Users without a main, without history, or whose
        latest history doesn't match their current corp have no data.
        """
        main_ids = User.objects.filter(
            id__in=[u.id for u in users]
        ).values_list("profile__main_character", flat=True)

        histories = CorporationHistory.objects.filter(
            character__character__in=main_ids)
        if self.corp:
            histories = histories.filter(
                corporation_id=self.corp.corporation_id)
        latest = histories.values(
            uid=F("character__character__character_ownership__user_id")
        ).annotate(max_id=Max("record_id"))

        results = {}
        for c in CorporationHistory.objects.filter(
            record_id__in=latest.values_list("max_id", flat=True),
            character__character__in=main_ids,
        ).values(
            ccid=F("character__character__corporation_id"),
            rcid=F("corporation_id"),
            uid=F("character__character__character_ownership__user_id"),
            std=F("start_date"),
        ):
            if not self.corp and c["ccid"] != c["rcid"]:
                continue  # History disagrees with the current corp.
            if c["std"] is None:
                continue
            days = (timezone.now() - c["std"]).days
            start = localize(c["std"].date())
            if days >= self.days_in_corp:
                msg = ngettext_lazy(
                    singular=f'{days:d} day (Since: {start})',
                    plural=f'{days:d} days (Since: {start})',
                    number=days)
            else:
                until = localize(
                    (c["std"] + datetime.timedelta(days=self.days_in_corp)).date())
                msg = ngettext_lazy(
                    singular=f'{days:d} day (Until: {until})',
                    plural=f'{days:d} days (Until: {until})',
                    number=days)
            results[c["uid"]] = FilterResult(days >= self.days_in_corp, msg)
        return results


class PVEIskFilter(_CharacterTotalFilter):
    class Meta:
        verbose_name = "Smart Filter: PvE ISK Earned"
        verbose_name_plural = verbose_name

    no_data_message = "No Wallet Data"
    data_section = "wallet"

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
        help_text="If set, members who have earned LESS than the threshold "
                  "will pass the test. Users with no wallet data always fail."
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

    def threshold(self):
        return self.isk_threshold

    def format_total(self, total):
        return f"{total:,.0f} ISK"

    def totals(self, ownerships):
        return {
            t["uid"]: t["total"] or 0
            for t in self._totals_queryset(
                ownerships.values_list("character_id", flat=True)
            ).values(
                uid=F("character__character__character_ownership__user_id")
            ).annotate(total=Sum("amount"))
        }


class _CharacterMatchFilter(ScopedFilterBase):
    """
    Shared logic for "does any in-scope character have a matching row"
    filters. Subclasses set data_section, the update_timestamps key showing
    the data was pulled, and implement matches().

    A user with a match passes. A user with no match fails if any in-scope
    character has data_section pulled, and is otherwise no data (so always
    fails, even reversed). The message lists "character: labels" per match.
    """
    data_section = ""

    class Meta:
        abstract = True

    def matches(self, ownerships):
        """
        (user_id, character_name, label) per matching row for ownerships,
        or None when the filter has nothing configured to look for.
        """
        raise NotImplementedError

    def evaluate_ownerships(self, users, ownerships):
        rows = self.matches(ownerships)
        if rows is None:
            return {}  # Nothing to look for: no data, so everyone fails.

        found = defaultdict(lambda: defaultdict(list))
        for uid, char_name, label in rows:
            found[uid][char_name].append(label)

        has_data = set(ownerships.filter(**{
            "character__characteraudit__update_timestamps__has_key":
                self.data_section,
        }).values_list("user_id", flat=True))

        results = {uid: FilterResult(False, "") for uid in has_data}
        for uid, chars in found.items():
            if getattr(self, "count_message_only", False):
                message = sum(len(labels) for labels in chars.values())
            else:
                message = "<br>".join(
                    f"{char}: {', '.join(sorted({str(x) for x in labels}))}"
                    for char, labels in sorted(chars.items()))
            results[uid] = FilterResult(True, message)
        return results


class AssetsFilter(_CharacterMatchFilter):
    class Meta:
        verbose_name = "Smart Filter: Assets in Locations"
        verbose_name_plural = verbose_name

    no_data_message = "No Asset Data"
    data_section = "assets"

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
        help_text="Negate the value of the filter, i.e. check for absence of "
                  "assets. Users with no asset data always fail."
    )

    def asset_query(self, ownerships):
        """Matching CharacterAssets for ownerships, or None if unconfigured."""
        types = list(self.types.all())
        groups = list(self.groups.all())
        categories = list(self.categories.all())
        systems = list(self.systems.all())
        constellations = list(self.constellations.all())
        regions = list(self.regions.all())

        type_query = models.Q()
        if types:
            type_query |= models.Q(type_name__in=types)
        if groups:
            type_query |= models.Q(type_name__group__in=groups)
        if categories:
            type_query |= models.Q(type_name__group__category__in=categories)
        if not type_query:
            return None

        assets = CharacterAsset.objects.filter(
            type_query,
            character__character__in=ownerships.values_list("character"))

        location_query = models.Q()
        if systems:
            location_query |= models.Q(location_name__system__in=systems)
            location_query |= models.Q(location_id__in=[s.id for s in systems])
        if constellations:
            location_query |= models.Q(
                location_name__system__constellation__in=constellations)
            location_query |= models.Q(location_id__in=SolarSystem.objects.filter(
                constellation__in=constellations).values_list('id', flat=True))
        if regions:
            location_query |= models.Q(
                location_name__system__constellation__region__in=regions)
            location_query |= models.Q(location_id__in=SolarSystem.objects.filter(
                constellation__region__in=regions).values_list('id', flat=True))
        if location_query:
            assets = assets.filter(location_query)

        if self.location_flags:
            assets = assets.filter(location_flag__in=self.location_flags)
        return assets

    def matches(self, ownerships):
        assets = self.asset_query(ownerships)
        if assets is None:
            return None
        return assets.values_list(
            "character__character__character_ownership__user",
            "character__character__character_name",
            "type_name__name")


class MiningFilter(_CharacterTotalFilter):
    class Meta:
        verbose_name = "Smart Filter: Mining Yield"
        verbose_name_plural = verbose_name

    no_data_message = "No Mining Data"
    data_section = "mining"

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
        help_text="If set, members who mined LESS than the threshold will "
                  "pass the test. Users with no mining data always fail."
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

    def threshold(self):
        return self.min_volume

    def format_total(self, total):
        return f"{total:,.1f} m3"

    def totals(self, ownerships):
        return {
            t["uid"]: t["total"] or 0
            for t in self._totals_queryset(
                ownerships.values_list("character_id", flat=True)
            ).values(
                uid=F("character__character__character_ownership__user_id")
            ).annotate(total=Sum("volume_yield"))
        }


class CurrentShipFilter(_CharacterMatchFilter):
    class Meta:
        verbose_name = "Smart Filter: The Current Ship being Flown"
        verbose_name_plural = verbose_name

    no_data_message = "No Location Data"
    data_section = "location"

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

    def matches(self, ownerships):
        types = list(self.types.all())
        groups = list(self.groups.all())
        systems = list(self.systems.all())
        constellations = list(self.constellations.all())
        regions = list(self.regions.all())

        ship_query = models.Q()
        if types:
            ship_query |= models.Q(current_ship__in=types)
        if groups:
            ship_query |= models.Q(current_ship__group__in=groups)
        if not ship_query:
            return None

        locations = CharacterLocation.objects.filter(
            ship_query,
            character__character__in=ownerships.values_list("character"))

        location_query = models.Q()
        if systems:
            location_query |= models.Q(current_location__system__in=systems)
            location_query |= models.Q(
                current_location__location_id__in=[s.id for s in systems])
        if constellations:
            location_query |= models.Q(
                current_location__system__constellation__in=constellations)
            location_query |= models.Q(
                current_location__location_id__in=SolarSystem.objects.filter(
                    constellation__in=constellations).values_list('id', flat=True))
        if regions:
            location_query |= models.Q(
                current_location__system__constellation__region__in=regions)
            location_query |= models.Q(
                current_location__location_id__in=SolarSystem.objects.filter(
                    constellation__region__in=regions).values_list('id', flat=True))
        if location_query:
            locations = locations.filter(location_query)

        return locations.values_list(
            "character__character__character_ownership__user",
            "character__character__character_name",
            "current_ship_name")


class Skillfilter(ScopedFilterBase):
    """
    In-scope characters between them meet every required skill list, and
    at least one character meets one of the single-required lists. Users
    with no skill data for any in-scope character have no data.
    """
    class Meta:
        verbose_name = "Smart Filter: Skill list checks"
        verbose_name_plural = verbose_name

    count_message_only = models.BooleanField(default=False)

    required_skill_lists = models.ManyToManyField(SkillList, blank=True)
    single_req_skill_lists = models.ManyToManyField(
        SkillList, blank=True, related_name="single_req")

    def evaluate_ownerships(self, users, ownerships):
        skill_lists = list(self.required_skill_lists.all())
        req_one = list(self.single_req_skill_lists.all())
        if not skill_lists and not req_one:
            return {}  # Nothing to check: no data, so everyone fails.

        in_scope = defaultdict(set)  # user_id -> {character_id}
        for uid, char_id in ownerships.values_list(
                "user_id", "character__character_id"):
            in_scope[uid].add(char_id)

        # The cache is keyed on all of a user's characters, so ask for whole
        # accounts and narrow to the scoped characters afterwards.
        accounts = providers.skills.get_and_cache_users(
            [u for u in users if u.id in in_scope])

        results = {}
        for uid, account in accounts.items():
            try:
                tables = {
                    name: table
                    for name, table in account["data"].get("skills_list").items()
                    if table.get("character_id") in in_scope[uid]
                }
                if not tables:
                    continue  # No skill data in scope.

                def passes(table, d_name):
                    # Only "_meta" left means no required skill is missing.
                    return len(table["doctrines"][d_name]) == 1

                message = []
                required_met = {skl.name: False for skl in skill_lists}
                for char, table in tables.items():
                    for d_name in required_met:
                        if passes(table, d_name):
                            required_met[d_name] = True
                            message.append(f"{char}: {d_name}")

                single_pass = False
                for char, table in tables.items():
                    for skl in req_one:
                        if passes(table, skl.name):
                            single_pass = True
                            message.append(f"{char}: {skl.name}")
                            break

                passed = all(required_met.values()) and (
                    single_pass or not req_one)
                results[uid] = FilterResult(
                    passed,
                    len(message) if self.count_message_only else "<br>".join(message))
            except (KeyError, AttributeError, TypeError):
                continue  # Malformed or missing cache data: no data.
        return results


class _CharacterRolesFilter(ScopedFilterBase):
    """
    Shared logic for role/title filters. A user is no data, and always
    fails, unless at least one in-scope character has roles data. Users
    with roles data but no match fail, which reversed_logic inverts.
    """
    no_data_message = "No Roles Data"

    class Meta:
        abstract = True

    def matching_character_ids(self, ownerships):
        """Character ids in ownerships that match, or None if unconfigured."""
        raise NotImplementedError

    def evaluate_ownerships(self, users, ownerships):
        with_roles = ownerships.filter(
            character__characteraudit__characterroles__isnull=False)
        matching = self.matching_character_ids(with_roles)
        if matching is None:
            return {}

        has_data = set()
        names = defaultdict(list)  # user_id -> [matching character names]
        for uid, char_id, name in with_roles.values_list(
                "user_id", "character__character_id", "character__character_name"):
            has_data.add(uid)
            if char_id in matching:
                names[uid].append(name)

        return {uid: FilterResult(bool(names[uid]), ", ".join(names[uid]))
                for uid in has_data}


class Rolefilter(_CharacterRolesFilter):
    """Any in-scope character holds any of the ticked corporate roles."""
    class Meta:
        verbose_name = "Smart Filter: Corporate Role checks"
        verbose_name_plural = verbose_name

    has_director = models.BooleanField(default=False)
    has_accountant = models.BooleanField(default=False)
    has_station_manager = models.BooleanField(default=False)
    has_personnel_manager = models.BooleanField(default=False)

    ROLE_FLAGS = (
        ("has_director", "director"),
        ("has_accountant", "accountant"),
        ("has_station_manager", "station_manager"),
        ("has_personnel_manager", "personnel_manager"),
    )

    def matching_character_ids(self, ownerships):
        query = models.Q()
        for flag, role in self.ROLE_FLAGS:
            if getattr(self, flag):
                query |= models.Q(
                    **{f"character__characteraudit__characterroles__{role}": True})
        if not query:
            return None  # Nothing ticked: no data, so everyone fails.
        return set(ownerships.filter(query).values_list(
            "character__character_id", flat=True))


class Titlefilter(_CharacterRolesFilter):
    """Any in-scope character holds the selected corporate title."""
    class Meta:
        verbose_name = "Smart Filter: Corporate Title checks"
        verbose_name_plural = verbose_name

    titles = models.ForeignKey(
        CharacterTitle, on_delete=models.CASCADE)

    def matching_character_ids(self, ownerships):
        return set(ownerships.filter(
            character__characteraudit__characterroles__titles=self.titles
        ).values_list("character__character_id", flat=True))


class LastLoginfilter(ScopedFilterBase):
    """
    The most recent login of any in-scope character is within
    days_since_login. Login data comes from corp member tracking, so users
    in corps without a tracking token have no data.
    """
    class Meta:
        verbose_name = "Smart Filter: Last Login Check"
        verbose_name_plural = verbose_name

    days_since_login = models.IntegerField(
        default=30,
        help_text="Days since last login of any Character in the accounts before failing the filter.")

    no_data_pass = models.BooleanField(
        default=False,
        blank=True,
        help_text="If there is no data (No Valid Corp Token) for a characters "
                  "account then should this filter automatically pass. Not "
                  "affected by reversed logic.")

    main_corp_only = models.BooleanField(
        default=False,
        blank=True,
        help_text="Only check characters in main's corporation.")

    def no_data_check(self):
        # The one exception to "no data always fails": missing login data
        # usually means the member's corp has no tracking token.
        return self.no_data_pass

    def evaluate_ownerships(self, users, ownerships):
        valid_logins = timezone.now() - datetime.timedelta(
            days=app_settings.CT_CHAR_MAX_INACTIVE_DAYS)
        co = ownerships.filter(
            character__characteraudit__update_timestamps__login__gte=valid_logins.isoformat(),
            character__characteraudit__last_known_login__isnull=False,
        )
        if self.main_corp_only:
            # A user without a main has no main corp, so nothing in scope.
            co = co.filter(character__corporation_id=F(
                "user__profile__main_character__corporation_id"))

        last_login = {}  # user_id -> most recent login
        for uid, login in co.values_list(
                "user_id", "character__characteraudit__last_known_login"):
            if uid not in last_login or login > last_login[uid]:
                last_login[uid] = login

        results = {}
        for uid, login in last_login.items():
            days_since = (timezone.now() - login).days
            results[uid] = FilterResult(
                days_since <= self.days_since_login,
                f"{login.strftime('%Y/%m/%d')} - {days_since} Days Ago")
        return results


class _CloneLocationFilter(_CharacterMatchFilter):
    """Clone rows (death or jump) at any of the selected locations."""
    no_data_message = "No Clone Data"
    data_section = "clones"
    clone_model = None

    class Meta:
        abstract = True

    def matches(self, ownerships):
        evelocation = list(self.evelocation.all())
        if not evelocation:
            return None
        rows = list(self.clone_model.objects.filter(
            models.Q(location_name__in=evelocation)
            | models.Q(location_id__in=[el.location_id for el in evelocation]),
            character__character__in=ownerships.values_list("character"),
        ).values_list(
            "character__character__character_ownership__user",
            "character__character__character_name",
            "location_id"))
        # No FK from location_id to EveLocation, so look the names up once.
        names = dict(EveLocation.objects.filter(
            location_id__in={loc for _, _, loc in rows}
        ).values_list("location_id", "location_name"))
        return [(uid, char, names.get(loc, str(loc))) for uid, char, loc in rows]


class HomeStationFilter(_CloneLocationFilter):
    """Any in-scope character's death clone is at a selected location."""
    class Meta:
        verbose_name = "Smart Filter: Home Station (Death Clone)"
        verbose_name_plural = verbose_name

    clone_model = Clone

    evelocation = models.ManyToManyField(
        EveLocation,
        blank=True,
        help_text="Limit filter to specific Structures",
    )


class JumpCloneFilter(_CloneLocationFilter):
    """Any in-scope character has a jump clone at a selected location."""
    class Meta:
        verbose_name = "Smart Filter: Jump Clone"
        verbose_name_plural = verbose_name

    clone_model = JumpClone

    evelocation = models.ManyToManyField(
        EveLocation, blank=True, help_text="Limit filter to specific Structures")


class CharacterAgeFilter(UserFilterBase):
    class Meta:
        verbose_name = "Smart Filter: Character Age Filter"
        verbose_name_plural = verbose_name

    min_age = models.IntegerField(default=30)

    reversed_logic = models.BooleanField(
        default=False,
        help_text="If set all user with age less than the min_max_age will pass the test."
    )

    no_data_message = "No Audit"

    def evaluate(self, users):
        """Age of the main from its earliest corp history start date."""
        rows = User.objects.filter(
            id__in=[u.id for u in users]
        ).annotate(
            min_timestamp=Min(
                'profile__main_character__characteraudit__corporationhistory__start_date')
        ).values_list("id", "min_timestamp")

        results = {}
        for uid, started in rows:
            if started is None:
                continue  # No corp history: no data.
            age = (timezone.now() - started).days
            start = localize(started.date())
            if age >= self.min_age:
                msg = ngettext_lazy(
                    singular=f'{age:d} day old (Since: {start})',
                    plural=f'{age:d} days old (Since: {start})',
                    number=age)
            else:
                until = localize(
                    (started + datetime.timedelta(days=self.min_age)).date())
                msg = ngettext_lazy(
                    singular=f'{age:d} day old (Until: {until})',
                    plural=f'{age:d} days old (Until: {until})',
                    number=age)
            results[uid] = FilterResult(age >= self.min_age, msg)
        return results
