"""Fixture helpers for the guide, which belongs to a provider channel (dev/changelog/2039).

A listing, a guide key, a stretch row and a first source are keyed on
`Channel.provider_channel_id`, so a test that holds a channel row asks through these.
"""
from app import db
from app.database import Channel, ProviderChannel
from tests.support import seed


def pc(channel) -> int:
    """The provider channel id of a Channel, or of a channel row id. Made on the spot for a
    fixture row no recompute reached (seed.stream_of())."""
    if not isinstance(channel, Channel):
        channel = db.session.get(Channel, int(channel))
    return seed.stream_of(channel)


def _stored(channel, column):
    db.session.flush()
    return db.session.query(column).filter(ProviderChannel.id == pc(channel)).scalar()


def first_source(channel):
    """The source the guide of this channel's provider channel starts with."""
    return _stored(channel, ProviderChannel.epg_source_id)


def override(channel):
    """The source a person chose for this channel's provider channel."""
    return _stored(channel, ProviderChannel.epg_source_override_id)


def set_first_source(channel, source_id) -> None:
    """Store a first source as a fixture; the app's one writer is app/epg_sources.py."""
    db.session.query(ProviderChannel).filter(ProviderChannel.id == pc(channel)).update(
        {'epg_source_id': source_id}, synchronize_session=False)
    db.session.flush()


def set_override(channel, source_id) -> None:
    """Store an override as a fixture; the app's one writer is set_source_override()."""
    db.session.query(ProviderChannel).filter(ProviderChannel.id == pc(channel)).update(
        {'epg_source_override_id': source_id}, synchronize_session=False)  # epg-override-write-ok: fixture
    db.session.flush()
