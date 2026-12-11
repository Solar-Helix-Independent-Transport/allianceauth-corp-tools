# Standard Library
from collections import defaultdict
from typing import List

# Third Party
from ninja import NinjaAPI

# Django
from django.utils.translation import gettext as _

# Alliance Auth
from allianceauth.services.hooks import get_extension_logger

# AA Example App
from corptools import models, providers
from corptools.api import helpers, schema

logger = get_extension_logger(__name__)


def _doctrine_rank(reqs: dict, skills: dict) -> tuple:
    """Sort key for one character's result in one doctrine - higher is better.

    Passed beats alpha restricted (every missing skill is trained, just not
    usable on an alpha clone) beats failed; ties go to the most trained SP.
    """
    missing = [k for k in reqs if k != "_meta"]
    meta = reqs.get("_meta") or {}
    total = meta.get("total_sp") or 0
    ratio = (meta.get("trained_sp") or 0) / total if total else 1
    if not missing:
        state = 2
    elif all(
        (skills.get(k) or {}).get("trained_level", 0) >= reqs[k]
        for k in missing
    ):
        state = 1
    else:
        state = 0
    return (state, ratio, -len(missing))


def _best_per_doctrine(account: dict, character_ids: set, doctrines: list) -> dict:
    """For each doctrine, the account's best character among
    `character_ids`, with only the skills and queue the doctrine still
    misses - all the matrix cell and its missing skills modal need."""
    best = {}
    for table in account.get("skills_list", {}).values():
        if table["character_id"] not in character_ids:
            continue
        for name in doctrines:
            reqs = table["doctrines"].get(name)
            if reqs is None:
                continue
            rank = _doctrine_rank(reqs, table["skills"])
            if name in best and best[name][0] >= rank:
                continue
            missing = [k for k in reqs if k != "_meta"]
            best[name] = (rank, {
                "character_id": table["character_id"],
                "skill_reqs": reqs,
                "skills": {
                    k: {
                        "active_level": table["skills"][k]["active_level"],
                        "trained_level": table["skills"][k]["trained_level"],
                    }
                    for k in missing if k in table["skills"]
                },
                "queue": {
                    k: table["queue"][k]
                    for k in missing if k in table.get("queue", {})
                },
            })
    return {name: data for name, (_rank, data) in best.items()}


class DoctrineMatrixApiEndpoints:

    tags = ["Corporation"]

    def __init__(self, api: NinjaAPI):
        @api.get(
            "corp/{corporation_id}/doctrines",
            response={200: schema.CorpDoctrineMatrix, 403: str},
            tags=self.tags
        )
        def get_corporation_doctrine_matrix(request, corporation_id: int):
            if not corporation_id:
                main = request.user.profile.main_character
                if not main:
                    return 403, _("Permission Denied")
                corporation_id = main.corporation_id

            corp = models.CorporationAudit.objects.visible_to(
                request.user
            ).filter(
                corporation__corporation_id=corporation_id
            ).select_related("corporation").first()

            if not corp:
                return 403, _("Permission Denied")

            doctrines = list(
                models.SkillList.objects.filter(
                    show_on_audit=True
                ).order_by(
                    "order_weight", "name"
                ).values_list("name", flat=True)
            )

            # Members whose main is in the corp, limited to the characters
            # the caller may see (the corptools HR permissions).
            characters = helpers.get_corporation_characters(
                request, corporation_id
            ).filter(
                characteraudit__isnull=False
            ).select_related(
                "character_ownership__user__profile__main_character"
            )

            accounts = defaultdict(list)
            mains = {}
            for c in characters:
                profile = c.character_ownership.user.profile
                accounts[profile.user_id].append(c)
                mains[profile.user_id] = profile.main_character

            skill_data = providers.skills.get_and_cache_users(list(accounts))

            members = []
            for user_id, chars in accounts.items():
                account = (skill_data.get(user_id) or {}).get("data") or {}
                # The row is named after the main - unless the caller can't
                # see the main, then after a character they can see.
                main = mains[user_id]
                if main.character_id not in {c.character_id for c in chars}:
                    main = min(chars, key=lambda c: c.character_name.lower())
                members.append({
                    "character": main,
                    "characters": chars,
                    "doctrines": _best_per_doctrine(
                        account,
                        {c.character_id for c in chars},
                        doctrines,
                    ),
                })

            members.sort(key=lambda m: m["character"].character_name.lower())

            return 200, {
                "corporation": {
                    "corporation_id": corp.corporation.corporation_id,
                    "corporation_name": corp.corporation.corporation_name,
                },
                "doctrines": doctrines,
                "members": members,
            }
