# User guide: after the first recording

The [quick start](QUICK-START.md) takes a new install to its first recording. This guide covers
what comes next: reading a recording's page properly, knowing which channels you can trust,
grouping copies of a channel so a recording can fail over, recording a show every time it is on,
and getting told when something breaks. Each section stands on its own, so skip to what you
need.

Install, configuration, network exposure, backups, upgrades and the Home Assistant integration
are in the [README](../README.md).

- [Reading a recording's page](#reading-a-recordings-page)
- [Health checks: can I trust this channel?](#health-checks-can-i-trust-this-channel)
- [Accounts, logins, hosts and providers](#accounts-logins-hosts-and-providers)
- [Merged channels and failover](#merged-channels-and-failover)
- [Finding a show: Search Programs](#finding-a-show-search-programs)
- [Recording a show every time it is on](#recording-a-show-every-time-it-is-on)
- [Sports schedules: following a league or team](#sports-schedules-following-a-league-or-team)
- [Recording profiles](#recording-profiles)
- [What happens to the file: joining and conversion](#what-happens-to-the-file-joining-and-conversion)
- [Getting told when something breaks](#getting-told-when-something-breaks)
- [Keeping ChannelBin off an account while you watch](#keeping-channelbin-off-an-account-while-you-watch)
- [Hiding channels and tagging programs](#hiding-channels-and-tagging-programs)
- [Readiness, Maintenance, Jobs and Logs](#readiness-maintenance-jobs-and-logs)
- [Settings](#settings)
- [Home Assistant](#home-assistant)
- [Watching your channels in an IPTV player](#watching-your-channels-in-an-iptv-player)

## Reading a recording's page

Open any recording from **Recordings**, Home or the TV Guide.

### The status

| Status | What it means |
|---|---|
| SCHEDULED | Waiting for its start time. In the guide it reads **Starting** for the few seconds between the start time and the capture actually starting. |
| RECORDING | Capturing now. |
| PAUSED | You paused it. Nothing is captured until you resume. |
| RETRYING | The stream stayed dead through repeated restarts. ChannelBin is waiting to try again; the page says when. |
| JOINING | The capture is over and the segments are being joined into one file. |
| ANALYZING | The joined file is being checked for damage. On a long recording this can take a few minutes. |
| CONVERTING | The file is being converted, to MP4 by default. |
| WAITING | Ready to analyze or convert, waiting for another recording to finish using the machine. |
| COMPLETED | Done. The file is on disk. |
| FAILED | Nothing usable could be captured. The page says why. |
| CANCELLED | You aborted it, or cancelled it before it started. |

While it records, the strip at the top says **Recording**, **Connecting**, or **Not capturing**
(with how long, and whether ChannelBin is reconnecting). That strip is the honest answer to "is
anything being saved right now", even when the status still says RECORDING.

### What happened

The **What happened** card is the first thing to read. It tells the recording's story in plain
words: when the stream dropped, how long nothing was captured, how many restarts it took,
whether a retry got the stream back, and whether it moved to another channel. When ChannelBin
knows whose fault a drop was (the provider sent its "channel offline" placeholder, refused the
login, or answered with an HTTP error), it says so. When it cannot tell whether the provider,
the network or the channel was at fault, it says that instead of guessing.

![A finished recording's page. What happened says the file holds 12m 30s of video, that the recording started 11 minutes into the program, that the stream stopped delivering video 14 times and a retry got it back, that 6m 17s of the window had nothing capturing, and that ChannelBin could not reach the server but cannot tell whose fault that was. The Details card below has a frame from the recording, a timeline of when it was capturing, and the file's size, video format, restarts, downtime and capture gaps.](screenshots/recording-what-happened.png)

A few numbers on the page are easy to mix up:

- **Downtime** is all the time nothing was being recorded, including waits between retries.
- **Capture gaps** are holes in the file itself. They are mostly inside Downtime, so What
  happened gives them together.
- A file can hold a few seconds **more** than the capture ran, because the stream sends a little
  buffered video when it connects. What happened says so when it is enough to notice.
- The **scheduled** length (from the guide), the **captured** length (what is in the file) and
  the **program** length can all differ. A recording started late or stopped early is shorter
  than its program.

### Finished: Recorded, Partial or Stopped early

In the TV Guide and on the Recordings page, a completed recording is one of:

- **Recorded** (✓): the whole scheduled window is in the file.
- **Partial** (amber ⚠): part of it is missing. The page says what and why.
- **Stopped early** (grey ■): you stopped it, and nothing else was lost.

![Three rows of the TV Guide marked Recorded, Stopped early and Partial.](screenshots/guide-recording-marks.png)

A program whose recording **failed** reads **Failed** in red in the TV Guide. Nothing is holding
that program, so you can record it again from the same click, and the program's actions also
open the failed recording to show what happened. A recording you cancelled leaves no mark.

### The event log

The **Event log** lists everything that happened to the recording, in order, each in plain words
with its internal name beside it in small print. It is the detail behind What happened. If you
report a problem, this is what to copy.

![Part of a recording's event log, newest first: Stream stalled, Restarting the capture, Segment started and a green Capture restarted, each with its time, its segment number and its internal name, such as STALL_DETECTED and RESTART_SUCCEEDED.](screenshots/recording-event-log.png)

### What you can do from the page

- **Stop** ends a recording gracefully and keeps everything captured so far.
- **Pause** stops capturing and frees the connection until you resume. The paused time is a gap
  in the file.
- **+30 min** pushes the stop time half an hour later, for a game that runs long. **Edit
  schedule** changes the times of a scheduled recording.
- **Switch channel** moves a running recording to another copy of the channel in its merged channel.
- **Abort** (in the **⋯** menu) kills the recording and discards what it captured. Use Stop
  unless you really do not want the file.
- **Play** on a finished recording plays its file in the browser. A converted MP4 plays with
  the browser's own controls for pausing and skipping. A recording kept as a `.ts` or `.mkv`
  file - and a failed or cancelled one whose file was kept - is repackaged for the browser as
  it plays, so it gets a position bar and skip buttons of its own under the picture, and each
  skip takes a moment to start again at the new spot. If the drive holding your recordings has
  spun down to save power, the first few seconds are spent waiting for it to wake, and the
  player says so.
- **Download file** (in the **⋯** menu) saves the recording's file to your computer.
  **Copy output path** gives you the file's location on disk.
- **Record again** on a finished recording, and **Find another airing** on one that went
  wrong, open a Programs search for the same title, so you can pick another showing on any of
  your channels.
- **Retry join** and **Retry conversion** show up when one of those steps failed and what it
  needs is still on disk.

## Health checks: can I trust this channel?

A **health check** opens a channel for a short while (30 seconds by default) and measures what
it sends: whether it plays, its resolution and frame rate, its bitrate, and whether it stalls.
It can also save a screenshot. Every result, and every recording made from the channel, feeds
the channel's **health score**.

### The health score

The score runs from 0 to 100 and is shown with a band: **Great** (90 and up), **Good** (80 and
up), **Fair** (50 and up) and **Poor** (below 50). It is a running average over the channel's whole life, so
one bad night does not sink a good channel, and recent results count more than old ones.

A check of a PPV, event or team channel counts only while its game is on, from the start to four
hours after. Outside that the channel is usually dark or showing something else, so the check
neither raises nor lowers the score, and its row in the channel's history says which game it was
outside of. If no game in the week around the check is listed on the channel, the check counts.

Watching a channel through the IPTV output counts too. When your IPTV player stays on a channel
for 5 minutes or more and then leaves for an ordinary reason (you changed channel, turned the TV
off, or a recording needed the connection), the channel's score goes up the way a recording that
went well raises it. When the stream goes bad and the play has to move off it, the score goes
down. Moving a play off a channel by hand from Watching now does not raise it.

Until a channel has **3 observations** (tests, recordings or IPTV output plays), its score is marked as too early to
rely on. A single test that scores 100 only tells you the channel played that once. The channel's
page says how many more it needs.

![The top of a channel's page: the channel is Healthy, passed its last test and is in the TV Guide, with Preview and Test now buttons. The Channel Health card shows a lifetime score of 83 from 3 observations, a screenshot from the last test, and what that test measured: 1920x1080 at 30 fps, 100% of frames, about 6 Mbps, no drops, AAC stereo audio.](screenshots/channel-health.png)

### Running a check

- **Test now**, at the top of a channel's page (or in the bar along the bottom on a phone),
  checks that one channel straight away. The page updates itself when it finishes, usually in
  well under a minute.
- **Preview** is different: it plays the channel live in the page so you can look at it, but it
  measures nothing and does not change the score.
- **The TV Guide health check** is the one ChannelBin keeps by itself. It tests every channel in
  your TV Guide every night at 2 AM, so you do not need to set anything up for the channels you
  watch. It is listed on Health Checks.
- **Your own scheduled health checks.** Every merged channel and every channel collection carries
  one health check. Use the **Health check** menu on its page to schedule it, run it now, pause
  it or skip its next run. A channel collection is the one to use for keeping an eye on a set of
  channels you do not record.

Health checks honor your account's connection limit, and they stay out of the way of
recordings: a check due while something is recording, or about to start recording, is put off.

ChannelBin runs one health check at a time. Start one while another is running and it asks
whether yours should wait: **Wait and run it after** puts it in line, and it starts by itself as
soon as the one before it finishes. A scheduled check that comes due while another runs waits in
line the same way. A waiting check shows on its own page and on **Jobs**, each with **Cancel run**.

### Health Check Profiles

A health check profile bundles the test length, the wait between channels, screenshots, and the
connection retry settings, so you can pick them by name. The wait is per IPTV account: a health
check tests on every account that carries its channels at once, and each account rests that
long after its own test. Having none is normal. Every health
check uses the defaults in **Settings → Health checks** until you give it a profile.

## Accounts, logins, hosts and providers

Most people add one account and never think about the rest of this section. It matters once you
have more than one way into an IPTV provider: a second username from your reseller, the extra
server names they sent you, or a second reseller selling the same service.

- **An account** is one channel list, fetched by one sync. Everything ChannelBin knows about
  what you can watch comes from an account's sync, along with its guide, its expiry date and its
  connection limit.
- **Hosts** are the other server names your reseller gave you for the same account. Add them on
  the account's **Hosts** card. Streams use the active host. When it stops resolving, ChannelBin
  moves every stream on the account to the next host that is turned on, and an alert says so.
- **Logins** are extra usernames and passwords the same account accepts, each with its own
  seats. Add them on the account's **Logins** card. Two logins mean two streams at once, and a
  login the server refuses is skipped for a while and the next one takes over.
- **A provider** is something you create on the **Accounts** page (it shows once you have two
  accounts). Putting accounts on a provider tells ChannelBin they reach the same service, so a
  channel that both of them list is one stream, reached two ways. Two accounts on a provider can
  also share a login, and its seats are then counted once.

### One account with several logins, or several accounts?

A login has no channel list of its own. ChannelBin assumes every login on an account can play
every channel on that account. That decides the choice:

| Use | When |
|---|---|
| **One account, several logins and hosts** | The logins are the same package from the same reseller: the same channels, just more connections. |
| **Separate accounts, put on one provider** | The packages can differ, which they often do between two resellers of the same service. |

Do not put a second reseller's login under your first account to save a sync. Say your main
account lists 20,000 channels and the second reseller's package carries 2,000 of them. Its login
would be handed channels it does not have. The recording or check would fail, and the failure can
look like a refused login and put that login in its cooldown. As separate accounts, each one's own
sync says what that reseller really carries. Each also keeps its own expiry date, sync history,
channel names, guide and numbers, so a problem with one reseller shows up as that reseller's.
The cost is one more sync and one more guide.

### What putting accounts on a provider gets you

Two resellers never hand out the same stream address, so without a provider ChannelBin cannot
tell that a channel on one account is the same stream as a channel on the other. Once they are
on a provider:

- **Search Channels** shows the stream once, as one channel, with a pill for each account that
  carries it. Searching a name another account gives it still finds it, and the channel's
  page lists every account's copy. **Search Programs** has **Show duplicates**, since each
  account's copy has a guide of its own.
- **Health checks** test each stream once, not once per account. A result about the stream
  (it plays, it is down, its picture) counts for every account's copy. A result about one
  account (its login was refused, it has expired, its host is down) stays on that account. When
  ChannelBin cannot tell which it was, it tries one other account before blaming the stream.
- **Recordings** move to another account's copy of the same stream when their own account cannot
  carry them, and say which account they used and why. A stream that is itself down is tried on
  one other account at most. Merged channels do the same (see the next section).
- **The IPTV output** plays a channel from another account's copy when its own account has no
  connection free.
- **Sports schedules** count a game's channels once, however many of your accounts carry each.

## Merged channels and failover

Providers often carry the same channel more than once: an HD and an SD feed, a backup feed, or
the same channel from a second IPTV provider. A **merged channel** holds those copies and treats
them as one channel.

- In the TV Guide it can be **one row** instead of several.
- A recording from it **starts on the copy with the best health score**.
- If that copy dies partway through, the recording **moves to the next-best copy** and carries
  on in the same file. What happened and the event log say when and why it moved.

This is the most useful thing to set up for the channels you care about most, and the reason the
health score exists. (Older versions of ChannelBin called these channel groups.)

If you have more than one account on the same IPTV provider, you do not need to add every
account's copy of a channel. When a channel's own account cannot carry the recording (no
connection free, the account blocked, its login refused), ChannelBin records the **same stream
through another of your accounts** before it moves to a different channel, and the
recording says which account it used and why. A stream that is itself down is tried on one other
account at most, then the recording moves on. Copies you did add are treated the same way: two
channels that are one stream on two accounts count as one channel with two ways to
reach it. A copy you added and turned **Recording** off for is never used. The advanced setting
**Use another account's copy of the same stream** (Settings → Recording) turns all of this off.

### Making a merged channel

- From **Channel Search**: tick the copies and click **+ Merge into one channel**. It asks for a
  name, sets up a health check, and then offers to put the new channel in your TV Guide.
- From **Merged channels**: click **+ New merged channel**, then **+ Add Channels** on its page.

Only want to test a set of channels, or send them to an IPTV player? Make a **channel
collection** instead: tick the channels and add them to one, or click **New collection** on the
**Channel collections** page. To put channels in a category IPTV players list, tick them and use
**+ Category**.

A merged channel's page lists one row per channel, sorted by name, however many of your accounts
carry it. The **Account** column shows the account a recording would start on, with "+2 more"
under it when other accounts carry the channel too. Each channel has two switches:

- **Recording**: whether you would record from this channel. Only channels with Recording on
  are used for recordings and failover.
- **Health check**: whether the merged channel's health check tests it.

Click a row to open it and see every account the channel is on, each with its own two
switches, score and last check. The one a recording starts on is marked **used first**. When
the accounts do not agree, the row's switch sits half way and says how many are on, such as
"2 of 3"; clicking it turns all of them on.

An account marked **auto backup** carries the channel without its copy being one you
added. The merged channel falls back to it when its own accounts cannot carry a recording.
It has one switch, Recording, and turning it off keeps recordings off that account for that
channel.

**DUP** under a channel's name means it is there twice on the same account. The second
row is the same stream through the same connection, so it adds nothing; **Remove
duplicates...** takes it out.

![A merged channel's page for Red Bull TV. Three copies of the channel from two accounts are one row each, with the account, Recording and Health check switched on, a score, the picture format and the bitrate. The copy a recording starts on is starred. Above the rows are its health, how many work, how many record and its format. Under them are its health check, scheduled weekly in the maintenance window, with its last run, where two passed and one failed, and its format setting.](screenshots/channel-group.png)

Turn on **In Guide** to make it a TV Guide row. A merged channel in the guide always needs at least
one copy with Recording on, because a guide row that cannot record anything would look normal
and never produce a file. Turning off the last one asks first, then takes it out of the
guide and cancels its scheduled recordings. While one of its recordings is running, ChannelBin
refuses instead.

### When it should be a channel collection

A merged channel that nothing records from only tests its channels, and a channel collection does
that better. **Move to a channel collection** in the page's **⋯** menu turns the whole merged
channel into a collection: its channels, its health check, the schedule and every past result go
with it, and the merged channel itself is gone. It waits while the health check is running or a
recording uses it.

When only some of the channels have Recording off, **Move test-only channels to a channel
collection** in the same menu moves just those into a collection of their own, with a health
check on the same schedule. The channels you record from stay where they are, with their switches
as you left them.

ChannelBin suggests either one at the top of the page once the merged channel is a week old and
has been checked. It does not suggest it when you have set anything only a merged channel can do,
such as a format, a recording profile or a TV Guide row.

### Different picture formats

Copies of a channel are not always the same resolution or frame rate. A merged channel can be set
to only record from copies that match one format, so a recording does not switch from 1080p to
720p halfway through. If no copy matches, the recording still runs, from the best copy available,
and the merged channel's page and the recording both say so. Adding a channel of a different
format is never refused; it is simply not picked while a format rule excludes it.

## Finding a show: Search Programs

**Channel Search** has two kinds of search, picked with the two pills at the top:

- **Search Channels**: one row per channel. "Which of my channels is this?"
- **Search Programs (EPG)**: one row per showing, from your accounts' program listings. "When is
  this on, and on which channel?" Type a show, a team or a word from a description, and every
  showing it finds has its time and a **Record** button.

Click into the search box to see **Search in**, which picks what your words are matched against
(channel name, category and ids, or program title, episode and description). **All words** or
**Any word**, beside the box, says whether every word has to match. **+ Filter** narrows the
results by account, category, health, merged channel, tag or status, and for programs by when,
day and time of day. **Saved searches** keeps a search under a name.

Program searches only reach as far as your listings do, which is usually about three days ahead.

![Search Programs (EPG) with "world cup" typed in: 38 airings on 6 channels, one row per showing with its program, its time (the first one on now), its channel and a Record button, and a "Create rule from this search..." button above the list.](screenshots/search-programs.png)

## Recording a show every time it is on

An **auto-record rule** is a Programs search that ChannelBin keeps running for you. Every
upcoming showing it finds is scheduled as an ordinary recording, now and again whenever the
listings refresh, so a weekly show or a team's games get recorded without you coming back.

1. Go to **Auto-record** and click **+ New rule**, or start from a search on Channel Search.
2. Search Programs for what you want until the results are exactly what you want recorded. The
   search becomes the rule, so what it shows is what the rule records.
3. Click **Create rule from this search...**, give it a name and choose its options:
   - **Recording profile** to record with.
   - **Skip repeats** so the same episode is not recorded twice.
   - **Limit** to at most so many recordings within so many hours.
   - **Cap on scheduled recordings**, how many it may have scheduled at once.

<img src="screenshots/auto-record-rule.png" alt="The Create rule from this search dialog: it explains that every upcoming program the search finds is recorded once, then has the rule's name, its recording profile, the Skip repeats switch, the optional Limit of at most so many recordings within so many hours, and the Cap on scheduled recordings." width="520">

The Auto-record page lists each rule with its next recording and when it last checked. **Check
now** runs one straight away. If a check could not schedule everything it found, the rule says so.

## Sports schedules: following a league or team

A guide listing says a game is on. It does not always say so the same way twice, and many sports
channels have no listings at all. **Sports** keeps the real schedule for the leagues
and teams you follow, from [TheSportsDB](https://www.thesportsdb.com/), and works out which of
your channels each game is on. An auto-record rule can then record a team's games by the game,
once each, instead of by whatever the listing happens to say.

**Following.** On **Sports**, click **Follow a league** and pick a league from the list, or type
a team's name. A league's page can follow every team in it or only the ones you choose. With
nothing followed, ChannelBin makes no calls to TheSportsDB at all. Once you follow something,
**Sports** opens on this week's events in every league you follow, soonest first, and the list of
leagues down the side opens each league's own page.

**A new schedule takes a while.** ChannelBin makes one call to TheSportsDB at a time, spaced
out so it stays well inside what their free service allows. The calls that find the games go
first and each team's other names, colors and badge come after, so the games show up
first and the matching gets better as the teams fill in. While it is working, the league's
page says how many calls are left, how many are ahead of them in line and about when they will
run.

**What a league's page shows.** **Games**, its first tab, lists each game with where it is in your
guide. Click that to see every listing ChannelBin matched to the game and why. A match is
*strong* when the listing names the league and both teams, or names no league but both teams by
their full names, side by side, and *weak* when it had to go on less, such as a city. Each listing is marked live or replay. If a channel is not that game, or you
would rather not watch it there, click **Remove...**. ChannelBin asks why (not this game, not in
your language, you don't like the broadcast, a poor picture, or something else in a reminder),
how far it goes (this game, every game of its league or its sport, every game, try it last
everywhere, or hide it), and whether every account's copy of the stream goes or only one
account's. It never records, cancels or deletes anything. The answer shows under **Removed** in
any game it reached and on the channel's page, under **Kept off games**, each with an **Undo**.
When a channel someone is watching has the wrong game, the wrong language or a bad picture, choose
**Problem with this channel?** in its menu on Watching now, or on the TV if you use the ChannelBin
TV app. Say what is wrong and what to avoid the channel for, and ChannelBin moves the player to
another channel showing the same thing. This works for a merged channel or a sports channel; a
single channel has no other one to switch to. When other people are watching on the same connection,
**Move the others too** is on, and each of them who has another channel moves as well; turn it off to
move only the play you picked. Moving from a TV on your own login always takes them along, and a
guest's TV moves only itself. If the channel is being recorded, the recording stays on it: only the
people watching move. For a game it starts on **This game**, so flipping back does not land you on the same bad
channel; otherwise it starts on **Just this play**, which keeps nothing. Every choice is still
there to pick.

**Event channels.** Some providers have numbered channels that are renamed for each game, such
as "NHL 02: Bruins @ Rangers", with no guide listings of their own. ChannelBin reads
those names too and shows them as *read from its name*. A name is weaker than a listing: it was
true when your account last synced, and the provider can rename the channel before the game. A
rule records from an event channel only when you turn on **Record from event channels**, and
only for a game that no guide listing carries.

**When a game is not matched: add the name your guide uses.** The league page's **Guide matching**
tab is where to look. ChannelBin finds a game by reading a listing for a name of the league and the
names of both teams, and both sets of names come from TheSportsDB. Your provider may spell them
differently.

- **Names for this league.** If your guide calls the league something TheSportsDB does not, add
  it here.
- **Other names for a team.** If your guide spells a team out where TheSportsDB uses initials,
  or the other way around, click **Add a name for a team**, pick the team and type the guide's
  spelling. Your names stay when ChannelBin reads TheSportsDB's again, which it does about once
  a week.
- **Categories.** If your provider has a category just for the league, add it, and a listing in
  that category counts as the league even when its title does not name it. **Replays only**
  marks a category that only shows old games. A category with "replay" in its name starts with
  it on, and the page tells you when it did. If a Replays-only category lists a coming game at
  the game's own start time, its row says so, because a rule and a sports channel both skip
  replays.

ChannelBin checks your guide again about a minute after any of these changes.

**PPV, event and team channels.** Many providers have channels set up for one event or one team.
They usually show nothing until the game starts, so they get less testing than your other
channels, but the picture is often good. **Use PPV, event and team channels**, on the Sports page
under **Settings**, decides whether games are taken from them. With it off, Record, auto-record
rules for a league, the sports channels on your IPTV output and health checks of a game all skip
them, and a recording never moves to one. Recordings already scheduled, channels you pick yourself
and merged channels you built still use them. A game that is only on these channels says so on its
row. A channel named only for a team, with nothing in its guide, is listed on that team's games under
**Team channels** for you to try, since it may not have the game: nothing records or plays from one
by itself. The setting starts off on a new install, and stays on if you were using ChannelBin before the setting
existed.

The table under that setting lists the categories these channels are in. ChannelBin goes by a
category's name, and also counts a category when more than half its channels list things like
"Next Game" or "No event" in your guide. **Add categories** adds one it missed, and **Remove** takes
out one that is wrong. Your answer always comes first, it covers every account with a category of
that name, and the health checks already on record are counted again to match. A category you
removed is under **Removed**, where **Put back** undoes it: the category's name and guide decide
again.

**Sports channels in an IPTV player.** With the [IPTV output](#watching-your-channels-in-an-iptv-player)
on, a followed team or league can have a channel of its own that plays the game from the same
channel Record or an auto-record rule would record it from, once your guide lists the game (a game
that only a channel's name mentions is recorded but not played yet). Between games it shows a waiting screen with the next game. **Start
broadcast** on a game puts it on air on those channels early, and stops by itself afterwards; **Stop
broadcast** takes it back to its own time, which is the "start early by" minutes before the game. In Redirect
mode the waiting screen ends on its own and you tune in again when the game is on.

**Channel it would use.** Beside Record on a league's page, this button opens the game's channels:
every channel carrying the game, in the order a recording would start on them and move along them
if one stopped working, each with its health and its latest check: worked, failed and why, or never
checked. The channel a recording would start on, and the one its sports channel would play, are
marked on their rows. **Details**, above the list and closed until you open it, says the same in
a line each, and why when the two differ or there is something to say (the IPTV output may not use
that account, a recording is already scheduled somewhere else), with the league's quality, the
last check of the game and how far a check goes. **Check channels** checks them now, down the list until enough have worked on different
accounts. It is greyed out until your guide lists the game. A scheduled or running recording of a
game has the same list on its page, with **Check now**.

**The networks a game is on.** For a league ESPN covers, each game's row says where ESPN lists it, under
its venue: the national networks first, then the home and away teams' own. They are words only. The
channel a recording or a sports channel uses still comes from your guide's listings, never from a
network's name. A rule's Expected games and Channel it would use's Details show them too. Turning
ESPN off for the league, or in Settings, takes them away.

**Checking a game's channels before it starts.** Each league's Game time settings card has
**Check channels before**: every game, the games you record (the default), the games you record
and the games on your IPTV output, the games on your IPTV output, or none. ChannelBin checks the
chosen games' channels a while before they start (how long is in Settings, under Health checks),
using only connections nothing else is using.

PPV, event and team channels are often dark until their game starts, so a check hours before says
little about them. If you let games use these channels, ChannelBin checks them in the first half
hour of the game instead. A recording also looks at them 20 minutes before it starts: one that
works goes first for that recording, and one that does not is not held against it.

**If a sport is not matching, please tell me.** Matching depends on how each provider's guide
words each sport, and I can only see my own providers. A league whose wording ChannelBin does
not know can go unmatched for a long time without anyone noticing. If games you follow are not
being found, or are matched to the wrong thing, open an issue (see
[Feedback](../README.md#feedback-and-contributions)) with:

- the league, as the Sports page names it
- one game it missed or got wrong
- the exact title and sub-title of a guide listing for that game, the first sentence of its
  description, and the channel and category it is on. For an event channel, the channel's name
- what the league page's **Guide matching** tab shows, and what the game's row says

Adding the name on the league's page fixes it for you in the meantime.

## Recording profiles

A **recording profile** bundles a filename template, padding before and after the program, and
the failure and timeout limits a recording runs with. Pick one by name when you schedule, give
one to an auto-record rule, or set one as a channel's default. Without one, a recording uses the
defaults in Settings. Manage them under **Recording Profiles**.

## What happens to the file: joining and conversion

A recording is captured in segments: a new one every time the stream is restarted. When the
capture ends, ChannelBin joins them into one file. Then, by default, it converts that file to MP4
and deletes the original `.ts`. Converting here means copying the video into a new container,
which is fast and loses nothing. It re-encodes the video only if the scan found damage that
would make seeking freeze in players like Plex, or if the stream changed picture size or frame
rate partway through. The event log names the reason whenever it re-encodes.

All of this is under **Settings → Recording**: **Post-process (remux)** turns conversion on or
off, **Output format** picks MP4 or another container, **Delete source .ts** keeps or removes the
original, and the re-encode settings choose when to re-encode and whether to use a GPU. A GPU
makes re-encoding far faster; the [README](../README.md#gpu-conversion-optional) covers setting
one up.

The file name comes from the **Filename template** in the same section (by default the date,
title, episode and channel), or from the recording's profile.

## Getting told when something breaks

Without a notification service, you only find out about a failed recording by opening ChannelBin
and looking. Turn one on:

1. Open **Alerts** (under System in the menu, or **All alerts** at the foot of the bell) and choose its
   **Notifications** tab.
2. **Add a service**: Discord, Home Assistant, Pushover, SMTP2Go (email) or WhatsApp. Paste its
   Apprise address, click **Save**, then **Send test** on its row to make sure a message actually
   arrives. Click a service to change it; **Remove** is in its menu.
3. Under **Delivery**, set **ChannelBin's address** to the address you open ChannelBin at, so a
   notification links straight to the recording or page it is about.
4. **Each kind of alert**, further down, lists every alert ChannelBin can raise with a line on when
   it fires. Its switch shows it on the Alerts page or hides it, and **Push to** picks the services
   it goes to. Both save as you change them. A hidden kind is never pushed.

Every alert also shows on the **Alerts** page, and the menu shows a count beside it. Most alerts
clear themselves when the problem goes away. Those stay on the page for a day under **Cleared
recently**, so an alert that came and went while you were not looking still leaves a trace.
**Dismiss** takes one you have read off the list. **Hide alerts like this**, in an alert's menu
there or in the bell, stops alerts like that one, or every alert of its kind, from showing or
being pushed; the **Hidden** tab lists what you hid and shows it again.

![The Alerts page with nothing active and two alerts under Cleared recently, both "Recording not capturing" for the same recording, each saying when it was raised, that it cleared itself a few minutes later, and linking to the recording.](screenshots/alerts.png)

## Keeping ChannelBin off an account while you watch

If you watch live TV on the same subscription and your plan allows one or two streams, a
recording or health check can take the connection your TV needs. **Block account use...** in an
account's **⋯** menu keeps ChannelBin off it for a while, or until a time you pick. No
recording, failover, health check or preview uses the account until then. A recording moves to
a copy of its channel on another account; one with nowhere else to go waits for the block to
end. The record dialog has the same option for the length of one recording.

If two accounts in ChannelBin reach the same IPTV subscription through one login, put them on a
provider and share the login (see [Accounts, logins, hosts and
providers](#accounts-logins-hosts-and-providers)): a block on one then covers the other too.
Otherwise, block both.

## Hiding channels and tagging programs

**Hide Rules** take channels out of your way without deleting them, by provider category, by
channel name or by the headings a lineup repeats, on top of hiding one channel at a time from its own page. A hidden channel drops
out of search, the pickers and the counts, keeps its own page, and stops having listings imported
for it. A channel in your TV Guide or a merged channel stays visible whatever a rule says.
ChannelBin starts with five rules that hide the divider rows some providers list between
sections, and one for lineups that list a single stream under a long run of names to make headings
such as "ALABAMA": it hides those lines and leaves the one with the channel's own name. Edit or
delete them like any other. An account's "hidden" count links here.

**Tags** find the little markers providers put in program titles, such as a tiny ᴸᶦᵛᵉ or ᴺᵉʷ. A
tag highlights the programs that carry its marker in the TV Guide and in program searches, and
lets you filter on them. In a filename template, `{tag:live}` writes "live" when the program has
that marker and nothing when it does not. ChannelBin starts with three: live, new, and 4k (the
superscript ᵁᴴᴰ and ᴴᴰᴿ markers).

## Readiness, Maintenance, Jobs and Logs

**Readiness**, under System in the menu, is where to look when you want to know whether the
install itself is healthy: every login, folder, tool and service ChannelBin depends on, each with
what it found and what breaks without it. The checks that cost something (opening a stream,
sending a notification) wait for you to click the button that runs them, which says how many are
left, such as **Run 4 more checks**. What needs you is listed first, then what is not set up yet,
then what works; open one to see its checks. The red and amber numbers beside Readiness in the
menu come from here.

**Maintenance** holds the rest of the upkeep, what you read on the left and what you do on the
right:

- **Storage**, **External tools**, **Search index** and **EPG similarity scan**: disk space, the
  ffmpeg and ffprobe versions and what the build includes, the state of the search index, and
  the last scan for guide ids that carry the same schedule.
- **Backup and restore**: back up your settings now, or pick an earlier backup, see what it would
  change, and apply it. Applying one always asks for a restart, so every restored setting
  takes effect. A full backup (database included) is covered in the
  [README](../README.md#backup-and-restore).
- **Support bundle**: one zip with what someone helping you would ask for. URLs and secrets are
  removed and account, channel and merged channel names are replaced, but look through it before you
  post it anywhere public: a recording name or a program title can still say more than you
  meant.
- **Service control**: restart ChannelBin. It asks first when that would interrupt a recording or
  other work, cut off someone watching, or make a recording about to start late. Anyone with
  ChannelBin TV open is told 10 seconds before. From version 0.20.0 of the app, what they were
  watching comes back by itself. If someone starts watching in those 10 seconds, it asks again.

**Jobs** lists everything ChannelBin runs on a schedule (syncs, health checks, recordings, clean-up
tasks) with when each runs next, and lets you run one now or skip its next run. Health checks
waiting for another one to finish are at the top, first in line first. The dot beside a job says
whether another job runs at the same time or close to it; **+ Filter** can list only those.

**Logs** shows the app's log as it is written, each line with its level in words (Debug, Info,
Warning, Error, Critical) and where it came from. Filter it by level, by where lines came from
(the chip's number is how many of the loaded lines did) or by its words; three noisy sources start
off. **Clear view** empties what is on screen; it does not touch the log file.

## Settings

Settings opens in **Basic settings**, which shows the settings a new user is likely to want.
Switch to **Advanced settings** to see everything; a section's foot says how many more it holds.
The sections are listed beside them (a **Section** bar on a phone), each with its count. Each
setting shows its config key beside its label, which is the name to search for in `config.yaml`
or in a support thread. The search box at the top finds a setting in either view, and
**Changed from default** lists only the ones you have changed. A setting another page holds too,
like the IPTV output's, says where under its words, with a link.

Running recordings keep the settings they started with. A change applies to the next recording.

## Home Assistant

ChannelBin has a read-only Home Assistant integration: what is recording right now, the next
recording, unread alerts, account health and more, as Home Assistant entities. Setting it up,
including turning on the API it uses under **Settings → Integrations**, is in the
[README](../README.md#home-assistant-integration). Home Assistant can also be a notification
service, under [Getting told when something breaks](#getting-told-when-something-breaks).

## Watching your channels in an IPTV player

ChannelBin can be an Xtream Codes source itself, so an IPTV player such as TiviMate adds it as an
account and sees your TV Guide - every channel and merged channel in it, filed by category in the guide's order, with the
guide's own listings - instead of the provider's whole list. A merged channel is one channel in
the player, played from the copy ChannelBin would record from right now, and if that copy dies
the picture moves to another one without the player noticing.

Set it up on the **IPTV Output** page, under Channels & guide: **Add a login** with a username
and password, then **Turn on**. Every IPTV player logs in with one of the **Logins**, yours
included, and each person can have their own. The page's **Connect an IPTV player** card has
what to type into the player, each with a Copy button: the server address, username and
password for an Xtream Codes account, or the M3U playlist and XMLTV guide addresses for a
player that takes those, for the login picked at its top. Put a channel in the TV Guide and it is in the player at its next
refresh. The page's numbers at the top count what players get, what is hidden, and what needs
attention: channels that cannot play right now or would play from a channel with a low health
score.

The page's **Channels** tab is the list as a player gets it: one row per category, in order, each
saying what it is, how many channels it sends and their numbers, and how many cannot play. Click a
row to go to the category's own page, where each channel has its **On the output** switch (off
keeps it from players while it stays in your TV Guide; on again and the player gets the same
channel it had before), **Preview**, and a menu. The search, and the **All**, **Hidden**, **Cannot
play** and **Low score** chips, find channels across every category, sent or not, and list them
under their category's row.

**Rename** in a channel's, a merged channel's or a category's menu gives it a name for the IPTV
output only: every player shows that name at its next refresh, while your TV Guide, recordings and
the rest of ChannelBin keep the real one. ChannelBin's own channels (sports, Up next and
picture-in-picture) keep their names, but their categories can be renamed.

The arrows on a category's row move it one place up or down the list, and **Move to the top** and
**Move to the bottom** are in its menu; on a phone the arrows are in the menu too. **Sort** keeps
them in order by name, date added or date changed instead of by hand (Manual); pick the one in use
again to reverse it. On a category's
page, a channel's arrows move it one place inside its category while the table is sorted by #, and
**Players get them by** sorts that category's channels for every player: in your IPTV provider's
order, by name, date added or health score, or by hand. An arrow on a sorted list keeps the order it
showed and switches it to Manual. **Move to another category** in a channel's menu puts it in
another category, and **Put back in ...** returns it to the one it arrived in. Channel numbers count
from 1 down the list, ChannelBin's own channels included.

A category's switch, or **Hide from players** in its menu, hides the whole category: players are
not sent it and the numbers after it move up, while its channels keep their own switches for when
it is shown again. Hiding one that someone is watching asks first and names how many players it
cuts. A channel or category that appears
later goes where its list's sort puts it, or to the end. If your IPTV provider stops sending a
category, its channels stay where they are and the category becomes yours, to rename or delete like
one you made. An empty one goes by itself after a week, unless you
renamed or hid it. A league's numbered sports channels move as one row.

**New category** makes a category of your own, "Sports" say, and opens **Add channels**, which puts
any mix of merged channels, single channels and channel collections in it. From **Search
Channels**, tick channels and use **+ Category** to put them in one you have or a new one. What you
add stays in the categories it is already in, so a channel can be in several, and each place has its
own number, name and **On the output** switch. A channel collection you add is one block that moves as
a whole, and a channel that joins or leaves the collection joins or leaves the category. A bar in the
category's settings can hold back channels a collection brings that fail their health check or score
too low; what you added by hand is always sent. A player is sent the category once something in it is
on the output. **Take out of ...** in a row's menu removes it from this category only. **Delete** in the category's menu
asks where to put channels you moved into it; the ones you added are only no longer listed there.

A category can also be built on one channel collection, which is a named set of channels
with a health check of its own (**Channel collections** in the menu). On **Search Channels**,
search for the channels you want (the movie channels of one provider category, say), use **Make a
channel collection** and tick **Also put it on the IPTV output**. ChannelBin runs that search
again after every account sync and guide import and every hour, so a channel your IPTV provider
adds joins and one it drops leaves, without any of them needing to be in your TV Guide. For a
collection you already have, use **Put on the IPTV output** on its own page, which takes it off
again too. That page's **Where it is used** lists every category it is in.

The two pages split the work. The collection's page has the search with **Edit search**, the
channels you added or left out by hand, the health check and the **History** of what joined and
left. The category's page has its name, its place, **Players get them by**, the bar, and an **On
the output** switch for each channel: turn one off and IPTV players stop getting that channel,
while it stays in the collection and keeps being checked. The category takes the collection's name
unless you give it one of its own with **Rename**. Taking the category off the IPTV output leaves
the collection as it is; deleting a collection that is on the output, or in a category of your own,
asks first and names each category.

Each channel plays as itself. A channel that leaves while someone is watching keeps playing, and
drops off the IPTV player's list the next time the player refreshes it; one that comes back later
is the same channel to the player. In **Choose channels**, a category built on a collection is one
choice, so a login that has it also gets the channels that join later.

A recording always wins. In the default **Proxy** mode ChannelBin holds the provider connection
for the IPTV player. When a recording of the channel being watched needs that connection, the picture
carries on after a short break: ChannelBin gives the player what it is recording. When a recording of
something else needs it, a merged channel or sports channel moves to another of its
channels that has a connection free. With nowhere to go, or on any other channel, the player is cut and
the Alerts page names the recording that took it; the player tunes in again on its own once a
connection is free. **Redirect** mode sends
the IPTV player straight to the provider instead - no failover, and ChannelBin cannot see when it
stops, so tell it how many connections recordings should leave alone, per account, on the
IPTV Output page. **Mixed** mode plays merged channels and sports channels through ChannelBin and
sends every other channel straight to the provider. Either one only sends a player straight to
the provider when its login is set to **Play straight from your IPTV provider at home**, with
Change in the login's row. That is off for a new login, since it hands that player your provider
login; every other login plays through ChannelBin in every mode. The page's **Watching now** card shows who is playing what, with a way to
stop a play. People on the same channel share one connection to your IPTV provider, so they are one
entry there, with a line for each of them; the time counts once for the account and in full for each
person. A channel that is being recorded is watched from the recording, which uses no connection of its
own, so you can watch what is recording on an account that allows one. Such a play has the badge
**A recording**, which opens the recording, and the recording's own page says how many are watching.
Nothing a viewer does can slow or stop the recording: a player that pauses, stops or moves to another
channel leaves it as it was, and if the recording's stream stalls twice in ten minutes while people watch
it, they are taken off so it can carry on. When the recording ends, the player goes on with a connection
of its own when one is free. A radio channel watched this way arrives in lumps several seconds apart, so
an IPTV player with a small buffer may pause on one. **Recent plays** keeps 30 days of plays that ended or were refused, each with
its reason.

To see what a player would get without opening one, press **Preview** on a channel's row on a
category's page, on a sports channel on a league's **Teams on the output** tab, or on a merged channel's own
page. It plays the IPTV output's own stream right in the page, waiting screen and Up next picture
included, and moves over by itself when the game comes on or the play switches channel. A preview is
a real play: it is listed in Watching now as "ChannelBin preview", it counts toward "IPTV players at
once", and a recording takes its connection like any other's. A merged channel's Preview works before it
is in the TV Guide.

Home's **Watching now** card shows the same plays at a glance. The setup steps and the three modes in more detail are in the
[README](../README.md#iptv-output).
