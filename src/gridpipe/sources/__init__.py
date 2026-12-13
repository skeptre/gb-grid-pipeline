from gridpipe.sources.base import Parsed, PayloadError, RecordError, Reject, Source, record_hash
from gridpipe.sources.carbon import CARBON_REGIONAL
from gridpipe.sources.elexon import DEMAND, FREQ, FUELHH, WINDFOR

SOURCES: dict[str, Source] = {
    source.name: source for source in (FUELHH, DEMAND, WINDFOR, FREQ, CARBON_REGIONAL)
}

__all__ = [
    'SOURCES',
    'Parsed',
    'PayloadError',
    'RecordError',
    'Reject',
    'Source',
    'record_hash',
]
