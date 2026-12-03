"""What Channels on the IPTV output lists, read the way its pages draw it (dev/changelog/1867): every
channel by its real name, from each category page's boot block. The IPTV Output page's Channels
card listed these rows until it became a summary, so a test about what a row says reads it here."""
import json
import re

from app import output_arrangement
from app import output_feed as feed


def output_items(client, fresh_session: bool = True) -> dict:
    """{real name: the category page's item} for every channel on the output. Everything the
    output lists is recorded first, as the first write after a sync records it (16.4), and the
    answers the output keeps are dropped so the pages read the tables as they are now.
    `fresh_session` drops the session first so a page reads what nested contexts committed; a
    test still holding rows it means to use afterwards passes False."""
    from app import db
    output_arrangement.reconcile()
    feed.forget_answers()
    if fresh_session:
        db.session.remove()
    listing = client.get('/iptv-output/arrange').get_data(as_text=True)
    out = {}
    for href in dict.fromkeys(re.findall(r'data-href="(/iptv-output/arrange/\d+)"', listing)):
        page = client.get(href).get_data(as_text=True)
        boot = json.loads(page.split('id="ct-boot">')[1].split('</script>')[0])
        out.update({it['real']: it for it in boot['items']})
    return out
