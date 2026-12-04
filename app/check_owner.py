"""Whose a health check is, and what it tests (DESIGN-output-feed.md 17.8, dev/changelog/1871).

An OnDemandTestJob belongs to a channel group (`group_id`) or to a dynamic category on the IPTV
output (`output_category_id`), never both. Every reader that needs a job's channels, its
owner's name or its owner's page asks here, so none of them branches on the two columns itself
and a third kind of owner is one more branch in this module.

Must be called inside an app context."""

OWNER_GROUP = 'group'
OWNER_CATEGORY = 'category'
#: A job with neither column set. Nothing makes one; a reader that meets one says so.
OWNER_NONE = 'none'


def kind(job) -> str:
    """OWNER_* for `job`."""
    if job.group_id is not None and job.group is not None:
        return OWNER_GROUP
    if job.output_category_id is not None:
        return OWNER_CATEGORY
    return OWNER_NONE


def target_lists(job) -> tuple:
    """(the channels `job` lists, in the order a run takes them; the ids among them a run
    skips). A group's are its members (channel_groups.check_target_channels()); a category's
    are worked out now from what its search matches (dynamic_categories.check_targets())."""
    owner = kind(job)
    if owner == OWNER_GROUP:
        from .channel_groups import check_target_channels
        return check_target_channels(job.group)
    if owner == OWNER_CATEGORY:
        from .dynamic_categories import check_targets
        return check_targets(job.output_category_id)
    if owner != OWNER_NONE:
        raise ValueError(f'unknown check owner {owner!r}')
    return [], set()


def run_channels(job) -> list:
    """The channels a run of `job` tests, in order."""
    channels, skipped = target_lists(job)
    return [ch for ch in channels if ch.id not in skipped]


def run_ids(job) -> list:
    """The ids of the channels a run of `job` tests, in no order. A category's is one query of
    ids: the monitored set asks this on a search's path, and a category can hold thousands."""
    if kind(job) == OWNER_CATEGORY:
        from .dynamic_categories import check_target_ids
        return check_target_ids(job.output_category_id)
    return [ch.id for ch in run_channels(job)]


def run_count(job) -> int:
    """How many tests a run of `job` makes, for an estimate: one for each provider stream
    among its channels, however many accounts' rows of it the check lists
    (app/stream_tests.py, dev/changelog/1884). A category's is one count query, since it can
    hold thousands of channels and nothing here needs their rows."""
    owner = kind(job)
    if owner == OWNER_CATEGORY:
        from .dynamic_categories import check_target_count
        return check_target_count(job.output_category_id)
    from .duplicate_streams import stream_keys
    from .test_lookup import stream_total
    ids = [ch.id for ch in run_channels(job)]
    return stream_total(ids, stream_keys(ids))


def owner_name(job) -> str:
    """The name of the group or category `job` checks, '' for a job with neither."""
    owner = kind(job)
    if owner == OWNER_GROUP:
        return job.group.name or ''
    if owner == OWNER_CATEGORY:
        from . import db
        from .database import OutputCategory
        from .output_arrangement import category_name
        cat = db.session.get(OutputCategory, job.output_category_id)
        return category_name(cat) if cat is not None else ''
    if owner != OWNER_NONE:
        raise ValueError(f'unknown check owner {owner!r}')
    return ''


def page(job):
    """The path of the page a check is shown and run from, None for a job with no owner: a
    check has no page of its own (dev/changelog/1077). A path and not a url_for(), since the
    Jobs list is also built with no request (tests/test_dynamic_category_checks.py holds the
    two paths to their routes)."""
    owner = kind(job)
    if owner == OWNER_GROUP:
        return f'/channel-groups/{job.group_id}'
    if owner == OWNER_CATEGORY:
        return f'/iptv-output/arrange/{job.output_category_id}'
    if owner != OWNER_NONE:
        raise ValueError(f'unknown check owner {owner!r}')
    return None


def touch(job) -> None:
    """Note on the owner that its check's settings changed, without committing: a group's
    "Updated" date moves (channel_groups.touch_group()); a category keeps no such date for its
    check, since its "Date changed" is about its channels."""
    if kind(job) == OWNER_GROUP:
        from .channel_groups import touch_group
        touch_group(job.group)
