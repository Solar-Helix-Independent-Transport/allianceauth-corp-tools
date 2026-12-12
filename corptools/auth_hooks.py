# Alliance Auth
from allianceauth import hooks
from allianceauth.services.hooks import MenuItemHook, UrlHook

from . import app_settings, models, urls


class MemberAudit(MenuItemHook):
    def __init__(self):

        MenuItemHook.__init__(
            self,
            app_settings.CORPTOOLS_APP_NAME,
            'far fa-eye fa-fw',
            'corptools:react',
            navactive=[
                'corptools:reactmain',
                'corptools:view',
                'corptools:react',
            ]
        )

    def render(self, request):
        if request.user.has_perm('corptools.view_characteraudit'):
            chars = request.user.character_ownerships.all(

            ).select_related('character__characteraudit')

            # Same for every character, so work them out once.
            check_keys = models.CharacterAudit.active_check_keys()
            time_ref = models.CharacterAudit.active_time_ref()
            inactive_count = 0
            for c in chars:
                try:
                    if not c.character.characteraudit.is_active(
                            check_keys, time_ref):
                        inactive_count += 1
                except models.CharacterAudit.DoesNotExist:
                    inactive_count += 1
            if inactive_count:
                self.count = inactive_count
            return MenuItemHook.render(self, request)
        return ''


class CorporationAudit(MenuItemHook):
    def __init__(self):

        MenuItemHook.__init__(self,
                              "Corporation Audit",
                              'far fa-building fa-fw',
                              'corptools:corp_react',
                              navactive=['corptools:corp_react'])

    def render(self, request):
        if any(
            request.user.has_perm(perm)
            for perm in [
                "corptools.show_if_director",
                "corptools.own_corp_manager",
                "corptools.alliance_corp_manager",
                "corptools.state_corp_manager",
                "corptools.global_corp_manager",
                "corptools.holding_corp_structures",
                "corptools.holding_corp_assets",
                "corptools.holding_corp_wallets",
            ]
        ):
            return MenuItemHook.render(self, request)
        return ''


class SovereigntyDashboard(MenuItemHook):
    def __init__(self):

        MenuItemHook.__init__(self,
                              "Sovereignty Dashboard",
                              'far fa-flag fa-fw',
                              'corptools:dash_react',
                              navactive=['corptools:dash_react'])

    def render(self, request):
        # Deliberately the same low bar as the dashboard API itself
        # (corptools.view_characteraudit) - this is the public, read-only
        # view, not gated behind the corp-manager perms Corporation Audit
        # requires.
        if not request.user.has_perm("corptools.view_characteraudit"):
            return ''
        # The dashboard shows every tracked hub regardless of viewer - if
        # there are none at all yet, the link would just lead to an empty
        # page, so don't show it.
        if not models.SovereigntyHub.objects.exists():
            return ''
        return MenuItemHook.render(self, request)


@hooks.register('menu_item_hook')
def register_menu():
    return MemberAudit()


@hooks.register('menu_item_hook')
def register_corp():
    return CorporationAudit()


@hooks.register('menu_item_hook')
def register_sov_dashboard():
    return SovereigntyDashboard()


@hooks.register('url_hook')
def register_url():
    return UrlHook(urls, 'corptools', r'^audit/')


@hooks.register("secure_group_filters")
def filters():
    # Hey nerd, if you create a filter BEFORE its registered here. It wont appear until you edit and save it.
    # Filters with required_modules are left out while those modules are off.
    _filters = [
        models.AssetsFilter,
        models.LastLoginfilter,
        models.FullyLoadedFilter,
        models.UpdateSectionFilter,
        models.DirectorCorpAuditFilter,
        models.Skillfilter,
        models.TimeInCorpFilter,
        models.CorporationHistoryFilter,
        models.CharacterAgeFilter,
        models.PVEIskFilter,
        models.Rolefilter,
        models.Titlefilter,
        models.HighestSPFilter,
        models.CurrentShipFilter,
        models.HomeStationFilter,
        models.JumpCloneFilter,
        models.MiningFilter,
    ]
    return [f for f in _filters
            if getattr(f, "is_available", lambda: True)()]


@hooks.register('discord_cogs_hook')
def register_cogs():
    return app_settings.CORPTOOLS_DISCORD_BOT_COGS
