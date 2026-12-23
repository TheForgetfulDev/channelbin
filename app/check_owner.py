"""Whose a health check is, and what it tests (DESIGN-output-feed.md 17.8, dev/changelog/1871).

An OnDemandTestJob belongs to the TV Guide (`is_system`, exactly one job), to a channel group
(`group_id`), to a dynamic category on the IPTV output (`output_category_id`) or to a channel
collection (`collection_id`, DESIGN-collections.md 8, dev/changelog/2260), never two of them.
Every reader that needs a job's channels, its owner's name or its owner's page asks here, so
none of them branches on the four columns itself and another kind of owner is one more branch
in this module.

Must be called inside an app context."""

#: The TV Guide itself: one job, made at first start and never deleted. It owned a channel group
#: with no members until dev/changelog/2259.
OWNER_GUIDE = 'guide'
OWNER_GROUP = 'group'
OWNER_CATEGORY = 'category'
OWNER_COLLECTION = 'collection'
#: A job with none of the four set. Nothing makes one; a reader that meets one says so.
OWNER_NONE = 'none'

#: The page of the TV Guide's check (routes/channels.py::channels_health_checks_guide).
GUIDE_PAGE = '/channels/health-checks/guide'


def kind(job) -> str:
    """OWNER_* for `job`."""
    if job.is_system:
        return OWNER_GUIDE
    if job.group_id is not None and job.group is not None:
        return OWNER_GROUP
    if job.output_category_id is not None:
        return OWNER_CATEGORY
    if job.collection_id is not None:
        return OWNER_COLLECTION
    return OWNER_NONE


def _set_of(job):
    """The membership engine's owner (channel_collections.Owner) for a category's or a
    collection's check, None for any other: the one place the two columns become one."""
    from .channel_collections import of_category, of_collection
    owner = kind(job)
    if owner == OWNER_CATEGORY:
        return of_category(job.output_category_id)
    if owner == OWNER_COLLECTION:
        return of_collection(job.collection_id)
    if owner not in (OWNER_GUIDE, OWNER_GROUP, OWNER_NONE):
        raise ValueError(f'unknown check owner {owner!r}')
    return None


def guide_job():
    """The TV Guide's own check, or None on a database whose first start has not finished
    (app/__init__.py makes the row, and nothing else makes or deletes one). One query."""
    from .database import OnDemandTestJob
    return OnDemandTestJob.query.filter_by(is_system=True).order_by(OnDemandTestJob.id).first()


def target_lists(job) -> tuple:
    """(the channels `job` lists, in the order a run takes them; the ids among them a run
    skips). The TV Guide's are worked out now from the guide
    (channel_groups.guide_check_targets()); a group's are its members
    (channel_groups.check_target_channels()); a category's and a channel collection's are
    worked out now from what the set holds (channel_collections.check_targets())."""
    owner = kind(job)
    if owner == OWNER_GUIDE:
        from .channel_groups import guide_check_targets
        return guide_check_targets()
    if owner == OWNER_GROUP:
        from .channel_groups import check_target_channels
        return check_target_channels(job.group)
    if owner in (OWNER_CATEGORY, OWNER_COLLECTION):
        from .channel_collections import check_targets
        return check_targets(_set_of(job))
    if owner != OWNER_NONE:
        raise ValueError(f'unknown check owner {owner!r}')
    return [], set()


def run_channels(job) -> list:
    """The channels a run of `job` tests, in order."""
    channels, skipped = target_lists(job)
    return [ch for ch in channels if ch.id not in skipped]


def run_ids(job) -> list:
    """The ids of the channels a run of `job` tests, in no order. A category's and a
    collection's is one query of ids: the monitored set asks this on a search's path, and
    either can hold thousands."""
    owner = kind(job)
    if owner in (OWNER_CATEGORY, OWNER_COLLECTION):
        from .channel_collections import check_target_ids
        return check_target_ids(_set_of(job))
    if owner not in (OWNER_GUIDE, OWNER_GROUP, OWNER_NONE):
        raise ValueError(f'unknown check owner {owner!r}')
    return [ch.id for ch in run_channels(job)]


def run_ids_by_job(jobs) -> dict:
    """{job id: run_ids(job)} for many checks at once, in a fixed number of queries whatever
    their number (the Health checks page, app/health_checks_view.py)."""
    from . import db
    from .channel_collections import check_target_ids_of
    from .database import Channel, ChannelGroupMember, ProviderChannel
    out, by_group, sets = {}, {}, {}
    for job in jobs:
        owner = kind(job)
        if owner == OWNER_GUIDE:
            out[job.id] = run_ids(job)
        elif owner == OWNER_GROUP:
            by_group[job.group_id] = job.id
            out[job.id] = []
        elif owner in (OWNER_CATEGORY, OWNER_COLLECTION):
            sets[_set_of(job)] = job.id
        elif owner == OWNER_NONE:
            out[job.id] = []
        else:
            raise ValueError(f'unknown check owner {owner!r}')
    if by_group:
        # A run tests a member when both its own switch and the channel's are on
        # (channel_groups.check_target_channels()).
        for group_id, channel_id in (
                db.session.query(ChannelGroupMember.group_id, Channel.id)
                .join(ProviderChannel, ProviderChannel.id == ChannelGroupMember.provider_channel_id)
                .join(Channel, Channel.id == ProviderChannel.lead_channel_id)
                .filter(ChannelGroupMember.group_id.in_(sorted(by_group)),
                        ChannelGroupMember.test_enabled.is_(True), Channel.test_enabled.is_(True))):
            out[by_group[group_id]].append(channel_id)
    for owner, ids in check_target_ids_of(sets).items():
        out[sets[owner]] = ids
    return out


def run_count(job) -> int:
    """How many tests a run of `job` makes, for an estimate: one for each provider stream
    among its channels, however many accounts' rows of it the check lists
    (app/stream_tests.py, dev/changelog/1884). A category's and a collection's is one count
    query, since either can hold thousands of channels and nothing here needs their rows."""
    owner = kind(job)
    if owner in (OWNER_CATEGORY, OWNER_COLLECTION):
        from .channel_collections import check_target_count
        return check_target_count(_set_of(job))
    if owner not in (OWNER_GUIDE, OWNER_GROUP, OWNER_NONE):
        raise ValueError(f'unknown check owner {owner!r}')
    from .duplicate_streams import stream_keys
    from .test_lookup import stream_total
    ids = [ch.id for ch in run_channels(job)]
    return stream_total(ids, stream_keys(ids))


def owner_name(job) -> str:
    """The name of what `job` checks, '' for a job with no owner. The TV Guide's check is
    named by itself, "TV Guide health check"."""
    owner = kind(job)
    if owner == OWNER_GUIDE:
        return job.name or ''
    if owner == OWNER_GROUP:
        return job.group.name or ''
    if owner == OWNER_CATEGORY:
        from . import db
        from .database import OutputCategory
        from .output_arrangement import category_name
        cat = db.session.get(OutputCategory, job.output_category_id)
        return category_name(cat) if cat is not None else ''
    if owner == OWNER_COLLECTION:
        from .channel_collections import owner_name as set_name
        return set_name(_set_of(job))
    if owner != OWNER_NONE:
        raise ValueError(f'unknown check owner {owner!r}')
    return ''


def names_by_job(jobs) -> dict:
    """{job id: owner_name(job)} for many checks at once: one query for each kind of owner
    whose name is not on the job or its loaded group."""
    from .database import ChannelCollection, OutputCategory
    from .output_arrangement import category_name
    jobs = list(jobs)
    wanted = {owner: [j for j in jobs if kind(j) == owner] for owner in (OWNER_CATEGORY, OWNER_COLLECTION)}
    out = {j.id: owner_name(j) for j in jobs if kind(j) not in wanted}
    if wanted[OWNER_CATEGORY]:
        names = {c.id: category_name(c) for c in OutputCategory.query.filter(
            OutputCategory.id.in_([j.output_category_id for j in wanted[OWNER_CATEGORY]]))}
        out.update({j.id: names.get(j.output_category_id, '') for j in wanted[OWNER_CATEGORY]})
    if wanted[OWNER_COLLECTION]:
        names = {c.id: c.name for c in ChannelCollection.query.filter(
            ChannelCollection.id.in_([j.collection_id for j in wanted[OWNER_COLLECTION]]))}
        out.update({j.id: names.get(j.collection_id, '') for j in wanted[OWNER_COLLECTION]})
    return out


def page(job):
    """The path of the page a check is shown and run from, None for a job with no owner: a
    check has no page of its own (dev/changelog/1077), and the TV Guide's is the page behind
    the guide's Health check tab. A path and not a url_for(), since the
    Jobs list is also built with no request (tests/test_dynamic_category_checks.py holds the
    paths to their routes)."""
    owner = kind(job)
    if owner == OWNER_GUIDE:
        return GUIDE_PAGE
    if owner == OWNER_GROUP:
        return f'/channel-groups/{job.group_id}'
    if owner == OWNER_CATEGORY:
        return f'/iptv-output/arrange/{job.output_category_id}'
    if owner == OWNER_COLLECTION:
        return f'/channel-collections/{job.collection_id}'
    if owner != OWNER_NONE:
        raise ValueError(f'unknown check owner {owner!r}')
    return None


def touch(job) -> None:
    """Note on the owner that its check's settings changed, without committing: a group's
    "Updated" date moves (channel_groups.touch_group()); a category keeps no such date for its
    check, since its "Date changed" is about its channels, and neither does a channel
    collection; the TV Guide keeps none."""
    owner = kind(job)
    if owner == OWNER_GROUP:
        from .channel_groups import touch_group
        touch_group(job.group)
    elif owner not in (OWNER_GUIDE, OWNER_CATEGORY, OWNER_COLLECTION, OWNER_NONE):
        raise ValueError(f'unknown check owner {owner!r}')
