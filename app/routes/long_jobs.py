"""The poll a page makes while a long request runs as a job (app/long_jobs.py)."""
from flask import Blueprint, jsonify

from .. import long_jobs

long_jobs_bp = Blueprint('long_jobs', __name__)


@long_jobs_bp.route('/api/long-jobs/<job_id>')
def long_job_status(job_id):
    """Where a job has got to, and once it has finished, the answer its request would have
    given (`job.result`: the status and the body). Unknown is a 404 in words: the job finished
    long enough ago to be forgotten, or ChannelBin restarted while it ran."""
    job = long_jobs.get(job_id)
    if job is None:
        return jsonify({'error': 'ChannelBin no longer knows about that job: it finished a while '
                                 'ago or ChannelBin restarted while it ran. Reload the page to see '
                                 'where things stand.'}), 404
    view = job.view()
    return jsonify({'success': True, 'running': 'result' not in view, 'job': view})
