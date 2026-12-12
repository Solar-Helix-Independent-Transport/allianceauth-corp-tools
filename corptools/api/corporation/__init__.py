from .activity_map import CorpActivityMapApiEndpoints
from .assets import AssetsApiEndpoints
from .at_a_glance import CorpGlanceApiEndpoints
from .dashboards import DashboardApiEndpoints
from .doctrines import DoctrineMatrixApiEndpoints
from .finances import FinancesApiEndpoints
from .list import ListApiEndpoints
from .mining import MiningApiEndpoints
from .sovereignty import SovereigntyApiEndpoints
from .status import StatusApiEndpoints
from .structures import StructureApiEndpoints


def setup(api):
    CorpActivityMapApiEndpoints(api)
    AssetsApiEndpoints(api)
    FinancesApiEndpoints(api)
    ListApiEndpoints(api)
    StatusApiEndpoints(api)
    DashboardApiEndpoints(api)
    StructureApiEndpoints(api)
    SovereigntyApiEndpoints(api)
    CorpGlanceApiEndpoints(api)
    MiningApiEndpoints(api)
    DoctrineMatrixApiEndpoints(api)
