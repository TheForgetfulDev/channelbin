# Changelog

Notable changes to ChannelBin, newest first. This project follows
[semver](https://semver.org): pre-1.0, MINOR releases may include breaking changes. Every
release is tagged `v<version>` in git, and the version the app is running is shown in the
page footer.

## 0.69.0 - 2026-12-29

Health checks now test on every IPTV account at once, so a long check is split between all the accounts that carry its channels and ends much sooner. There is also more say in which channel is tried first: you can set the language you want to hear, marking a bad channel during a game skips the ones like it, and you can correct which categories count as PPV, event and team channels.

ChannelBin TV, the app for watching ChannelBin on a TV, is still in testing and has not been released yet. This release has more of the groundwork for it.

**Added**

- Health checks test on every account that carries their channels at the same time, one channel per account, and each account rests between its own tests. With three accounts a check takes about a third of the time. This covers every health check, including the ones before a game or a recording. An account that is blocked or switched off is left alone.
- A running health check shows a line for each account: the channel it is testing, its time, data, drops and screenshot, or why it is not testing. Home has a short version, and the activity log can be narrowed to one account.
- A channel collection's page shows its running health check at the top and marks the channels being tested, as a merged channel's page does.
- Test selected on a channel collection tests only the channels you tick. Select all takes every channel your search and filters leave.
- Language, in Settings under Choosing channels, is the language you want to hear. A channel whose health check measured another one is tried after the working channels, and is never left out. It starts on Any language, which changes nothing.
- Skip channels like one you mark, in the same place: when you say something is wrong with a channel during a game, the same channel in another quality or from another feed is tried after that game's other channels. It is on to start, and the dialog has a switch for one time.
- The Sports page's Settings tab lists the categories that count as PPV, event and team channels and says why each does. You can add one it missed or remove one that is wrong. A category also counts by itself when more than half its channels list things like "Next Game" or "No event" in the guide.
- A channel named only for a team, with nothing in its guide, is listed on that team's games under Team channels, as one that may have the game. Nothing records or plays from one by itself.
- Groundwork for ChannelBin TV: pausing a live channel, skipping back a few minutes and going back to live. It is off to start, with a switch for each login on the IPTV Output page.

**Changed**

- When games may use PPV, event and team channels, those channels are checked in the first half hour of the game, not two hours before it when most are dark. A recording also looks at them 20 minutes before it starts, and one that works goes first for that recording. A league's or team's automatic check still tests them before the game.
- A PPV, event or team channel with no health score of its own ranks by how its category's checks went on that IPTV provider in the last 30 days. A scheduled recording on one in a category that nearly always fails now gets a warning.
- A play or a recording that lands on a channel with sound and no picture moves on to another channel, when there was a picture before or when it is for a game. A radio channel you pick still plays.
- An auto-record rule uses a channel you kept off a game only when nothing else it found has the game, and the recording says so.
- A health check's time estimate counts every account it will test on.
- Deleting an account, and other dialogs that start a long job, show their progress in the dialog, and a refusal stays there to be read.

**Fixed**

- An auto-record rule that matched more than 1,000 upcoming showings was marked broken and recorded nothing. It now runs, up to 50,000 showings, and its page says so when there are more.
- Cancel and delete, pressed just as a recording ended, could delete the pieces it was being joined from.
- When a channel recorded for less than about a minute before the provider's "channel offline" clip, that minute was thrown away with the clip. Cutting the clip off could also take up to 5 seconds of the channel.
- A channel set to be tried last in a merged channel could still be tried before one that was failing its health checks.
- A scheduled recording of a merged channel could name a channel you had kept off that game.
- With "Use PPV, event and team channels" off, Record, a rule or a recording leaving a full account could still pick one.
- An event channel left over from an old game could be matched to the same two teams' next game.
- A PPV channel renamed for its next game was not matched to it while its guide still said the last game had ended.
- A game's copies on general channels such as ESPN+ could be missed when a lineup's guide gave them the same event as the league's own channel.
- Pressing "Problem with this channel?" just as the channel died could move the play twice, or leave a connection to the provider open with nobody watching.
- A viewer already moving to another account was cut off when a recording took their old connection.
- A play that had moved a few times in a couple of minutes could be cut off for being idle while the TV was still reading.
- A play that went on after the recording it was watching finished said no connection was free. It now says the recording finished.
- A sync or a playlist refresh could start on an account in the moment its delete began.
- A league's automatic check set to find channels on several accounts could stop after trying one.

## 0.68.0 - 2026-12-27

Everyone watching the same channel on the IPTV output now shares one connection to the IPTV provider, and a channel that is being recorded is watched from the recording, with no connection of its own. The provider's "channel offline" clip is kept off the TV, the Up next channels are redrawn, and a new switch decides whether games are taken from PPV, event and team channels.

ChannelBin TV, the app for watching ChannelBin on a TV, is still in testing and has not been released yet. This release has more of the groundwork for it.

**Added**

- People watching the same channel on the IPTV output share one connection to the IPTV provider. Each still has their own buffer and limits, and the connection closes when the last one leaves.
- A channel ChannelBin is recording can be watched on the IPTV output from the recording itself, so it plays even on an account that allows one connection. Nothing a viewer does can slow or stop the recording. When it ends, the player goes on with a connection of its own if one is free.
- When a recording starts on the channel someone is watching and needs their connection, the picture carries on from the recording after a short break. It used to be cut, or moved to another channel.
- Use PPV, event and team channels, on the Sports page under Settings, decides whether games are taken from those channels. It is off on a new install and stays on for an install that is upgraded.
- The Up next channels can show the latest results, a racing series' last race and a soccer league's table. This is off to start, since a score can spoil a game you have not watched.
- "Problem with this channel?" has Move the others too, for when other people are watching on the same connection.
- A merged channel's Activity tab lists its IPTV output plays.
- When a play moves to another channel, its history also names the channels left out because their account was blocked or the login does not play from it.
- Groundwork for ChannelBin TV: hiding event channels with nothing on, sorting a league's channels by when their games start, naming rows after their games, keeping each TV's settings, and a notice before a restart, after which the channel comes back by itself.

**Changed**

- The Up next channel for every league is one list by start time for the next 3 days, each game with its league's logo and name. Every Up next channel with more than one page shows which page is up and when it changes. (#75)
- The Up next pages and the sports waiting screens no longer drift around the screen. (#74)
- Watching now and Recent plays show people sharing a connection together. The time counts once for the account and in full for each person. Someone watching from a recording is marked A recording, and the recording's page says who is watching.
- A health check of a PPV, event or team channel counts toward its score only while its game is on, whether it passed or failed. Checks already on record are gone through again at the upgrade.
- A channel with no health score yet ranks a little below one known to work, where it used to rank in the middle.
- For a game, a channel marked to be tried last, or whose latest health check failed, goes after the game's other channels.
- A game is not taken from a channel whose health check found sound and no picture while another channel has a picture. The check now says "No picture: this channel sent sound only".
- An IPTV output category that no IPTV provider sends any more is now yours, to rename or delete. An empty one goes by itself after a week, unless you renamed or hid it.
- The Sports page loads faster on a busy day.

**Fixed**

- The provider's "channel offline" clip, about ten minutes of black, played on the TV before ChannelBin moved to another channel. It is now held back and dropped, whether it comes at the start or while the channel is playing, and it is cut off the end of a recording's segment. (#380)
- An M3U playlist that gave a channel's number to a different channel renamed the old one where it stood, which could leave a merged channel holding the wrong channel. The new one is now added beside it.
- An account delete stopped by a recording left the account without its syncs, and deleted it at the next restart. The delete is now called off and the account stays.
- An EPG source could be refreshed while its account was being deleted.
- Cancel recording could still delete a recording that started in the same instant.
- A recording moved off an account for a block could not go back once the block ended.
- A lineup could keep naming a guide its account no longer had.
- A guide choice asked for while another was being made could be lost.
- When two channels in a collection turned out to be the same stream, what you had set for them there could be lost.
- Hiding a very large selection of channels failed.
- Moving a play off a channel by hand could raise that channel's health score.
- In redirect mode, a sports channel's waiting screen did not count toward the login's stream limit or show whose it was.
- An error while checking one live preview stopped every later preview from being looked after.
- An Up next page could name a placeholder channel as the place to watch a game.
- The time above the TV Guide and a channel's What's on read "4:00 PM - 4:00 PM" when the filter matched nothing. (#384)
- On a phone, Search's box left the screen as the list scrolled. (#387)
- Home's setup banner disappeared when the setup steps could not be read. It now says so.
- A collection's history said a channel "left" when it had only fallen under its category's bar.
- Some saves on a recording's page and in the record dialog gave no sign that they had not finished.
- A very long number in an address or a request gave a server error on more than a dozen pages. It is now treated as not a number.

## 0.67.0 - 2026-12-25

A set of channels can now be saved as a channel collection, with a health check of its own and a place on the IPTV output, and channel groups are now called merged channels, since that is what they do. Every health check is listed on one page, a channel's guide times can be moved by hand, and a guide refresh no longer empties the guide while it runs.

This release also has the first groundwork for ChannelBin TV, an app for watching ChannelBin on a TV. The app is a work in progress and has not been released yet. It is in testing now and will be available soon.

**Added**

- Channel collections: a named set of channels, filled by a saved search, by channels picked by hand, or both. Each has its own health check, history and page, and can be put on the IPTV output as a category. (#389)
- A Health checks page, under System, lists every health check: the TV Guide's, each merged channel's, each collection's, and those for games coming up, with how the channels did and when each runs next.
- A default health check profile, in Settings, for every check that names none. (#376)
- A health check profile can skip channels checked in the last X hours. (#377)
- A health check can test only channels that have never been checked. (#375)
- Each test in a channel's history says what ran it, with a link.
- Set time offset, on a channel's Guide tab, moves one guide source's times for that channel by up to 24 hours either way. Listings already held move at once, and every refresh keeps to it. (#57)
- A merged channel that is only there to be tested can be turned into a channel collection from its own page, keeping its check and results. One that records from some of its channels can move the rest out.
- A Back to the top button on every page, on a phone. (#373)
- Settings for how full the disk may get before it turns amber or red.
- The MCP tools say in a sentence why a recording failed or was canceled, beside the code.
- Groundwork for ChannelBin TV: the settings and the API the app will use, off by default. The app is still a work in progress and is not available yet, so there is nothing to connect for now.

**Changed**

- Channel groups are called merged channels everywhere, and what is in one is a channel, not a member. Nothing about how they record or fail over has changed.
- An IPTV output category filled by a search is now a channel collection that is on the output. Yours are converted at the upgrade and keep their channels, their channel ids in IPTV players, their history and their health check. Categories arranged by hand stay as they are.
- A channel in a category built on a collection has its own On the output switch.
- Testing one channel, and a game's button that made a channel group, now make a channel collection.
- "Problem with this channel?" replaces Move to another channel on Watching now and on a finished play. When a game is on, it starts on keeping the channel off this game.
- The TV Guide's health check has its own page, separate from merged channels.
- The best guide source for a channel is now the one that describes more of its listings. How far ahead it runs only breaks a tie.
- The disk readouts all turn amber at 80% and red at 90%. Home, Maintenance and Readiness used to turn amber at 75%.
- Restart in Settings also names anyone watching and any recording about to start.
- A game TheSportsDB no longer lists and ESPN says is postponed or canceled is no longer matched to channels.
- On a phone held sideways, menus and dialogs use the screen's full height, and the player shows its picture and status line without scrolling.

**Fixed**

- A guide refresh emptied its channels' guide for minutes before filling it again.
- Compare sources called a schedule that runs a steady time off "Unrelated". It now says Shifted, and by how much. (#385)
- Some channels held two versions of a program that had already aired.
- A guide source that had never refreshed kept its channels after its listings ran out, leaving them with an empty guide.
- When the IPTV output changed a play's source, the stream's timestamps started over, which could freeze the picture in a player.
- A connection cut at an unlucky moment could end ffmpeg at the reconnect instead of carrying on, in recordings, IPTV output plays and previews.
- Clearing a number box in Settings saved an empty value, and a refused save left the control showing what was not saved. Empty values already saved go back to their defaults at the upgrade. (#386)
- Restoring a config backup that turned a service off left its plays running.
- Switching the IPTV output off the public port left plays from outside running.
- A lineup switched off, deleted or moved while its file was downloading was stored as if it had not been.
- A sync could start on an account that was being deleted.
- Recording a replay of a game kept the game's channels from being checked before it started.
- A new game could start with a deleted game's automatic checks counted as its own.
- Setting up a merged channel for recording before any of its channels had a known picture format switched nothing on, with no message.
- The Failed number on a merged channel's page and the filter it sets listed different channels.
- A double click on Stop, Cancel or Delete in the Recordings list could say "Recording not found" over one that worked.
- The TV Guide's Health check tab stopped updating for good after one failed read.
- On a phone, a menu opened near the bottom of the screen ran behind the tab bar.
- The last two dates on the Usage charts ran into each other.
- An address or a request with a number too large or a field of the wrong type gave a server error on some pages. It is now refused properly.

## 0.66.0 - 2026-12-23

An account's sync can wait its turn behind whatever is running, an end date can be set by hand for a provider that reports a wrong one or none, and the sports pages say which channel a game is taken from and why. Filtering on Search, a group's page and Recordings now works one way, through + Filter, and dialogs and menus stand out from the page in every theme.

**Added**

- When a sync is refused because something else is running, Wait, then sync puts it in line: it starts by itself once nothing is in the way, the account says it is queued and behind what, and it can be taken out again. The Jobs page's Run now has the same choice. (#369)
- An account and each of its logins can be given an end date by hand, used in place of what the provider reports. The week's warning, the alerts and the pages read the date in force and show the provider's beside it. (#374)
- A second login typed on the Logins card now has its own status and end date, read at each sync, and warns a week before it ends as an account does.
- Each channel on a game's channel list and its check page says in one sentence how it got on the list and what put it in its place.
- A league's Add categories dialog shows which accounts carry each category, offers categories named with a guide's name for the league (with Add name beside them), and can search every category on every account.
- The Replacements page can remove the ticked channels from their groups.
- A lineup category's page has Hide this category, which opens a new hide rule already filled in, and a Tags column showing what the playlist file says about each line.
- Filters on a group's page can be saved and picked again.
- Shift-click ticks or unticks every row between the last one ticked and this one, and what was ticked is still ticked after opening a channel and coming back.
- The API's Test now can run on a chosen health check profile, and a channel's tests can be read back as JSON.

**Changed**

- Dialogs, phone sheets, menus, the side panel and the guide's popovers are drawn on a surface of their own that stands out from the page, worked out from each theme's colors.
- On Search, + Filter and Filters open the same thing, and the counts under the search box open Filters at the option behind them. The menu under the search box has one Add a filter in place of its filter shortcuts, and more room for Search in.
- A group's page narrows its list with + Filter alone: the Select button and the row of quick chips are gone, the tick box is always there, and its notices are shorter with their buttons on the right.
- The Recordings list's row of chips is a Progress filter on + Filter, and a big number puts it on the bar as a chip.
- A click on a tick box's cell ticks the row, and the logo beside it no longer opens the channel.
- Home's header chip shows only when live updates have stopped for a few seconds. Home's default layout puts Watching now, Recordings, The last 14 days, Health check and Timeline in the main column and Accounts beside them.
- On a league page and the Sports page, "Live on N channels" and a click on a game's row open Channel it would use. A game's check page shows one row per stream, opening to every account that carries it.
- A recording of a game applies the league's recording quality where its channel is picked, the same way the IPTV output does, so Record, a rule and the game's pages agree on the channel.
- A recording of a game ends no earlier than the latest end among the game's live listings, and says so.
- A pay-per-view, event or team channel's failure in the 48 hours before its game, with the offline clip, no data or no answer, is kept on its history as "Not counted: before its game" and no longer lowers its health score. Earlier failures of this kind are marked at the upgrade.
- The health checks before a game skip one ESPN says is postponed or canceled, or that TheSportsDB no longer lists. A league's page says when ESPN reports a game canceled.
- Add selected to guide on Search adds the ticked channels not already there, asks first, and says how many it leaves alone.
- The TV Guide's program panel closes on a click outside it.
- A channel a lineup names is drawn under the lineup's name and logo on the recordings pages, the Dashboard, the Groups list and health check results too, and a Channels search sorts by the name and category shown.
- A failed account sync or EPG source refresh says why in one plain sentence naming the host.
- The Delete missing channels dialog links to the channels it would delete, as a search.
- Logos the logo route fetches are kept while the logo cache is on, one file per address, and a failed fetch is not tried again for a day.

**Fixed**

- A login with its own host list kept sending new streams to the old host after the playlist moved to a new one. (#379)
- A playlist-changed alert's title was cut off mid-sentence. (#383)
- Adding a login that matches one already on the account read as if the username were taken, with no way forward. It now names the row and says what to do. (#381)
- A dismissed "EPG source expires" alert came back within the hour. (#382)
- A race the guide splits into two listings was not matched on those channels. (#138)
- Cancel recording could delete a recording that had already started.
- A request with a number such as 1e999 or Infinity crashed about twenty routes. It is now refused with a 400.
- The TV Guide said nothing when its grid failed to load or a layout or saved search failed to save.
- Home's timeline drew its hour ticks off the display timezone's hours.
- The Logs page's live view split multi-line entries and stopped following the log after it rolled over.
- One dropped status request ended the live preview's updates while the video played on.
- A search whose total could not be counted showed no pager, so nothing past the first page could be reached.
- The filename designer's day chips said "Tomorrow" for today in timezones far east of UTC.
- Adding a racing league, and the auto-record rule form for one, said "games" where the sport says race or match.
- A channel group with Recording off on every member could stand in for a game's channels, leaving its channel list, check and failover with fewer channels.
- A group member with no guide could be taken for a game the group's other members did not show.
- A game's listings dialog drew every channel of a big group at once and could hang the page.
- A start marked live on two channels outvoted the real start marked live on a hundred.
- Highlights and pre-match or post-match shows could match a live game.
- Listings that shorten a race weekend's name, such as "Formula 1 : Las Vegas Practice 2", were only weak matches, so Record and rules did not take them.
- A bowl game listed by its bowl's name alone was not matched.
- When the guide got shorter, games past its new end still counted as carried.
- Under "go by TheSportsDB", a block that opened early for the pregame had its end pushed later by the same amount.
- The Programs page's facets and category filters slowed down once a lineup existed.
- A channel only a lineup names was missing from a search showing hidden channels when its lines were hidden, and sorted out of place by category.

## 0.65.0 - 2026-12-22

The last pages are in the new look, so the redesign is complete with this release. Get started, the sign-in page and the remaining phone lists are rebuilt, and the bar along the bottom of a phone now holds the pages you pick. There is still work to do to dial things in, and smaller fixes and adjustments across the pages will follow in later releases.

**Added**

- The tabs on a phone's bottom bar can be chosen: up to five pages plus More, which can move too, from Edit tabs in More or the Phone tabs row in Settings. The choice is saved once and used on every phone.
- Settings' Display section has Theme and Phone tabs rows.

**Changed**

- More shows every page as a tile, with Edit tabs, Theme, Log out and the version pinned below the list.
- Get started is one column of cards: the four steps as rows with a progress bar, folded away once all are done, then the optional steps and the help cards, all in shorter words. Home's setup banner uses the same words.
- The sign-in page's notices are easier to read, and the page fits a phone held sideways.
- On a phone, a rule's Coming up, History and Expected games, AI MCP's "What it can read" and the EPG manager's channel list show as cards.

**Fixed**

- With the sidebar folded, its foot (the theme button and the button that opens it again) sat below the bottom of a short window, with no scrollbar to say it was there.
- A long account name pushed Get started and Home sideways on a phone.
- Get started's Readiness card lost its number badges while the sidebar was folded.
- A rule's page scrolled sideways on a phone when its team and league names were long.

## 0.64.0 - 2026-12-21

A channel several accounts carry now behaves as one channel when one account's copy is hidden, deleted or drops off its list, deleting a big account no longer gets in the way of recordings, and lineups keep their guides and logos current.

**Added**

- A scheduled recording whose channel no IPTV subscription lists right now shows a Not listed chip on the Recordings list and on its page, with the reason and what brings it back.
- "Added to the TV Guide" and "Removed from the TV Guide" show on a channel's page for every account that carries it, each saying which account's page it was done from.

**Changed**

- Delete missing channels moves a scheduled recording to another account's copy of the same channel instead of refusing. It still refuses for a recording that has started or has no other copy to move to.
- A failed lineup refresh says why in one plain sentence naming the host, on the Jobs tab, the lineup's badge, its banner and its alert.

**Fixed**

- Deleting a big account held the database long enough that a recording starting or failing over meanwhile could fail. Its channels now go 500 at a time with a running count, and a delete a restart interrupts is finished at the next start.
- Deleting an account while one of its channels was recording left the recording naming a channel that was gone. The delete is now refused and names the recording.
- A channel several accounts carry kept its guide source when one account's copy was hidden, shown again or deleted, until the next guide import. It now picks its guide again right away.
- A sync could hide a new account's copy of a channel that a channel group holds, until the next hide pass.
- A lineup that changes a channel's guide id left the old id's listings showing for up to 6 hours. The lineup refresh now refreshes the guide at once.
- A channel group's row in the TV Guide and in the Channels search did not use the lineup's logo for the channel serving it, so it could show no logo or an old one.
- The preview for joining a provider could say a channel "would have no guide" when the join leaves it on a source it still holds.

## 0.63.0 - 2026-12-21

The new look reaches the TV Guide, Alerts, Settings, the System page, the Library pages, Auto-record, the profile pages and AI MCP, and + Filter works better on every list. The new design is still a work in progress, but it is getting close: most pages are now rebuilt, and the ones that are not keep their old layout in the new colors until a later release.

**Added**

- Hovering a recording on the TV Guide or a channel's What's on lights the whole recording, across every program it covers. A click where a recording runs asks what to open: each recording there, earliest first, or the program.
- "Hide alerts like this" hides alerts like one alert or a whole kind of alert, from the Alerts page or the bell. A hidden kind is never pushed either.
- A channel's page shows a Catch-up badge with the number of days when the provider keeps an archive of past programs, and its Accounts tab says what each account's provider reports about it.
- A filter whose rows carry several values, such as the TV Guide's Tags, can ask for any or all of the ones picked, said on one chip.

**Changed**

- The TV Guide and a channel's What's on are in the new look: the grid sits in a card with the status bar at its foot, logos sit on a light tile and each row's left edge shows its health. One + Filter beside the search (tag, recording, marks, length, channel, account, provider, rating) replaces the Tags and Length panels, and a "Search whole guide" line replaces the Search all button.
- The guide's own health check is a Health check tab beside the guide, with its schedule, its last runs and the last run's channels.
- A group's What's on has the guide's search, + Filter, hover and click, in place of its two rows of chips.
- A filter chip on any list page opens its filter so it can be changed, and only its x removes it. The Filter menu is as wide as its rows need.
- Alerts, hidden alerts and Notifications are three tabs of one Alerts page. The Alerts tab has four big numbers, a search and + Filter. Notifications lists push services as rows edited in a dialog, and every kind of alert in a table with one sentence on when it fires, a switch and a push picker that save as they change.
- Settings shows each section as a card with an icon and a count, beside a rail with icon tiles. A setting that the IPTV Output page or the Notifications tab also holds links there.
- The System page's Readiness tab shows its verdict as a banner, and what ChannelBin can do under Needs you, Not set up and Working. Jobs is a table with a search, + Filter and sortable headings. Logs is one card that fills the screen, with each line's level as a badge in words. Maintenance is two columns: what you read beside what you do.
- Hide channels' rules are a table filtered by status, type and account. Tags are rows you open. Replacements is a table with an Account column, filtered by status, account and group, with Accept selected in place of Accept all.
- The EPG manager opens on a list of accounts, grouped by provider, when two or more accounts read an EPG source.
- Auto-record is one row per rule, and a rule's page has tabs: Expected games, Coming up, History and Settings, where the rule's form is edited in place.
- The profile pages are one row per profile beside a Defaults card, and the create and edit dialog has Basic and Advanced.
- The AI MCP page has four tabs: Connect an app, History, What it can read and Settings.
- Notifications no longer offers "Recording started over connection limit", which nothing raises.

**Fixed**

- A kind of alert turned off on Notifications stayed off the Alerts page but was still pushed.
- A Settings search that matched nothing left a section lit on the rail, and the rail could name a section of which only a few pixels showed.
- On a phone, the IPTV output page's recent plays no longer squeeze a channel's name.

## 0.62.0 - 2026-12-18

ESPN joins TheSportsDB on the Sports pages: a game that runs long is recorded to the end, the games TheSportsDB's free key leaves out are found, and each game shows its TV networks. The new look reaches the Accounts pages, a recording's page and a channel's page, and the slowest list pages answer much faster. Pages that have not been rebuilt yet keep their old layout in the new colors, and more of them change in later releases.

**Added**

- ESPN's schedule is kept beside TheSportsDB's for the leagues ESPN has (NFL, NBA, NHL, college football, the Premier League, Formula 1 and NASCAR's top two series), each ESPN game tied to TheSportsDB's with the reason, at about 25 calls a day. A league's page lists every ESPN call, and Sports Schedules says when ESPN refuses or changes its answers while everything from TheSportsDB keeps working. ESPN can be turned off for every league in Settings, or for one league on its page.
- A game ESPN says is still on keeps recording, and keeps playing on its sports channel on the IPTV output: overtime, extra innings or a rain delay are recorded to the end rather than to the end of the listing, up to 6 hours past it. A game ESPN says is postponed or canceled is still recorded, with a note, and its sports channel stops offering it.
- The games TheSportsDB's free key leaves out (the NBA's season and college bowl weeks are cut at 50 games) are found from ESPN's list and looked up on TheSportsDB by their two teams and their day.
- Each game's TV and streaming networks from ESPN, the national ones first and then each team's own, under its venue on a league's page, Every league, a rule's Expected games and Channel it would use. They are for reading only: the channel a recording uses still comes from your guide.
- A guide listing that never names the league still counts as the league's game when it names both teams by their full names, such as "Washington Wizards vs. Toronto Raptors", and no other league you follow has either team.
- An AI app connected to ChannelBin can ask how each IPTV output play's stream is arriving right now (seconds of program per second, frame rate, bitrate), how many times it reconnected and its newest ffmpeg warnings.
- Every page sends a Server-Timing header, so a browser's network tools show how long the server took to build it.

**Changed**

- The Accounts list is rebuilt in three tabs, Accounts, Providers and Usage: four big numbers over one list of accounts in a band for each provider, with a search, chips and a Sort. Home draws the same account row.
- An account's page has five tabs: Overview, Logins and hosts, Guide, History and Settings. The Settings tab replaces the edit dialog and saves the whole tab at once, asking before you leave with a change unsaved.
- Add account opens as a dialog over the Accounts list, with a Provider choice, in place of a page of its own.
- Name matches are tables you can search, sort and filter, one row per channel with the accounts that carry it in a column, and Select all with Accept selected or Reject selected.
- A recording's page opens with the channel's logo, the recording's name, its chips (the rule that made it among them), a banner for its state and four big numbers, over Overview, Segments and Event log tabs. Customize this page arranges Overview's cards for a desktop and a phone, Segments is a table its headings sort, and the Event log can be searched and turned to oldest first.
- A channel's page opens the same way, over Overview, Guide, History, Accounts and Settings tabs. Its settings are a list saved as each one changes, in place of the Settings dialog, and History shows every activity entry, test and recording that scored it, 25 at a time, sorted by any heading. Compare guide sources and the page of a channel no account carries have the same look.
- Home, Accounts, Channel groups, Sports and IPTV output answer much faster on a large setup.

**Fixed**

- A channel whose last test passed but whose health score is still failing shows an amber "Passed its last test" naming the score, not a green Healthy.
- Escape in a dialog opened from another dialog closes only the top one.
- The support bundle leaves out provider usernames, provider hosts written without a scheme and, with names hidden, provider, lineup and converted account names.
- An NBA team channel's "Next Game:" slate no longer matches as the game and moves its start, and a re-air of an earlier season's game no longer matches as this season's.
- The health badge on the Sports pages is no longer red at a score of 100.
- A filter chip made by + Filter keeps the spaces between its words, and an empty state's icon sits in the middle of its tile.

## 0.61.0 - 2026-12-16

One channel, however many of your IPTV subscriptions carry it. A stream that two or three of
your accounts all carry is now one channel everywhere in ChannelBin: one row in search, one
guide, one place in a channel group, the TV Guide and the IPTV output, with each account a way to
reach it. On top of that, a provider can hold curated channel lists, called lineups, and the IPTV
output says far more about every play. The new look is still being rolled out: pages that have
not been rebuilt yet keep their old layout in the new colors, and more of them change in later
releases.

**Upgrading**

- The first start after upgrading from an earlier version reorganizes your accounts, channels,
  guides and history around channels that are shared between accounts, and turns any account
  that is really a curated list into a lineup. On a large setup this can take several minutes or
  more. The web page does not load until the first part is done, and ChannelBin can be slow for
  a few minutes after that while the rest finishes in the background. Leave the container
  running until it has finished.
- Reload the channel list in each IPTV player afterwards (see the first item under Changed).

**Added**

- Lineups. A provider can hold curated channel lists that name, order and group the channels
  its accounts carry. Each provider's card on the Accounts page has a Lineups section (an
  account on no provider has a Lineups card on its page), each lineup has a page with Channels,
  Activity and Settings tabs, and each of its categories has a channel table where one channel
  can be set to always show or always hide. A channel a lineup names shows the lineup's name,
  logo and category in search and in every picker.
- An account that is really a curated list, a playlist that streams through your other
  accounts' logins, is turned into a lineup of its provider by the upgrade, keeping its groups,
  recordings, rules, guide, health history and usage, with a report on the lineup's Activity
  tab. After that nothing is converted unasked: a change that would make an account a list asks
  first.
- A channel a lineup names that none of your accounts lists is a row in the Channels search and
  has a page of its own, with its guide and its note. Nothing tries to play it: a recording
  waits for it, and a health check or a preview skips it.
- Every IPTV output play names, for each channel it was on, the channel and its account (both
  linked), the provider login, the host it streamed from and what the guide showed, in Watching
  now on Home and the IPTV Output page and in Recent plays.
- A chip in the top bar, beside Recording now, counts the plays going through the IPTV output
  and opens a list of them.
- A channel's Activity Timeline lists every IPTV output play it served, and an account page's
  Logins card names what holds each login's connections right now. (#77)
- The Sports page has a Kept off tab listing every channel the stop-using dialog keeps off a game
  or out of use, newest first, each with an Undo.
- A finished play in Recent plays and on the Activity tab has a Stop using item for each channel
  it was on, so a bad channel can be blocked without tuning back in to it.
- Usage is counted on the account whose login actually carried the stream, the Accounts list
  shows a total per provider, and an account's page has a table of what each login carried.
- A channel's page lists every account that carries it, and shows a health score for the stream
  itself beside each account's own.

**Changed**

- **Breaking:** A plain channel's id on the IPTV output changed once with this release, and
  copies of one stream in a category a search fills are one channel now. Reload the channel list
  in each IPTV player after upgrading; a favorite or a recording timer the player keeps for a
  plain channel has to be set again. Channel groups, sports channels, Up next and
  picture-in-picture channels keep their ids.
- Search Channels shows one row per channel, however many accounts carry it, with the first
  account and a count of the rest, and the names the other accounts give it. Show duplicates is
  gone: there is no copy left to show or hide.
- A channel's notes, default recording profile, pacing, health check switch, TV Guide row and
  guide listings belong to the channel, not to one account's copy of it: set one from any
  account's copy and every copy has it. The Programs search lists a showing once.
- A channel group holds a channel once, and leaving out one account for a channel in a group is
  a setting of its own. Deleting one account's copy no longer removes the channel from a group
  while another account still carries it.
- A recording picks the account it records from when it starts, and a deleted copy moves its
  scheduled recordings to another account that carries the channel. The setting that kept
  recordings off other accounts' copies is gone: they are always used.
- The IPTV output offers a channel while any account that carries it may be played from, and
  deleting one account's copy no longer ends the channel's number, place or switch. Switching
  an account off for the IPTV output also stops plays that would stream on its logins.
- A sports match belongs to the channel, so a game on a stream several accounts carry is
  matched once.
- A finished play's line on the Activity tab links every channel it moved between.

**Fixed**

- A play's failover that could not get a connection on a channel's account no longer counts that
  channel as failed for the rest of the play, so it comes back to it once the account frees up.
- Move to another channel in Watching now keeps the stop-using dialog's answer before it moves
  the play, so a move that is refused or ends the play no longer loses it.

## 0.60.0 - 2026-12-13

The first part of a new look for ChannelBin. The redesign is a work in progress: this release
brings a new frame around every page, a new Home and a first set of rebuilt pages, while every
other page wears the new colors over its old layout until a later release reaches it. Expect
more pages to change, and some of what is here to be adjusted, as the rest arrives. Also
themes, a week's warning before an IPTV subscription ends, and a Matches by provider card on
the Sports pages.

**Added**

- Themes. The theme button at the foot of the sidebar (Theme under More on a phone) picks how
  ChannelBin looks: System, the default, which is ChannelBin Dark while the device is set to
  dark and ChannelBin Light while it is set to light; either of those outright; one of 13
  base16 themes; an accent color over any of them; seven colors of your own; or any base16
  scheme pasted in as YAML. Every page, the sign-in page included, is drawn in the theme from
  its first paint.
- An account within 7 days of the end date its Xtream provider reports is marked on the
  Accounts list, gets a notice on its page and on Home, and raises an alert that clears itself
  when a renewal moves the date. The mark turns red once the subscription has ended. An account
  that uses another account's login is warned with it.
- The Sports page and each league's page have a Matches by provider card: for each IPTV
  provider, how many of the listed events its accounts found and on how many channels, broken
  down by the guide each listing came from.
- Sports matching reads a listing titled with the league alone, such as "NHL Hockey", whose
  description's first line names the two teams.
- A channel group's channel list, and a game's, shows 100 channels at a time with Prev and Next
  and a page size (50, 100, 250, 500 or All) shared by every group.
- The Hide Channels Add rule picker leaves off categories an enabled rule already hides and
  says how many, and Edit as pattern turns a pick into a wildcard before saving. The Grouped
  view has its own sort for the groups.

**Changed**

- The redesign, still in progress: every page wears the new navy look, with solid status
  chips, larger card headings, rounder corners and restyled buttons, switches, menus, dialogs
  and tabs. Every page has the same header, and About is a button in it that opens a dialog.
- A new frame around every page: a sidebar in four groups (Watch, Library, Output and Admin), a
  sticky top bar that names where you are and holds the bell and the activity chips, and on a
  phone a tab bar along the bottom (Home, Guide, Search, Sports, Accounts, More). The bell
  replaces the alert banner above every page. Pages stop at 1680 pixels wide unless wide mode
  is on.
- The Dashboard is now Home, rebuilt: four big numbers, Watching now, the recordings in
  progress, a Timeline that draws health checks and long jobs as bars under the recordings,
  each account, the next health check and about how long it runs, and the last 14 days.
  Customize this page keeps one layout for a desktop and another for a phone.
- Rebuilt in the new look: Recordings, a band a day with cards on a phone; Channel groups, a
  row a group that opens its page, with the TV Guide's own health check moved to a button on
  the TV Guide; a group's page, as Channels, What's on, Activity and Settings tabs, its
  settings saved as they change; the Sports page, now every followed league's events this week,
  and each league's page, with its logo, a list of leagues down the side and five tabs; and
  IPTV Output, as Overview, Logins, Channels, Picture-in-picture, Activity and Settings tabs,
  its Channels tab and each category's page included.
- Readiness, Jobs, Logs and Maintenance are the four tabs of one System page.
- Search: the filters open in a side panel, a Sort button names and changes the order, every
  row leads with its channel's logo instead of a letter, and a row's badges are small marks
  after its name.
- Dialogs open wider by default.

**Fixed**

- Moving an IPTV output play by hand from Watching now was refused whenever the next channel
  down was on an account with no free connection, even when channels further down were on free
  accounts, and a "Hide it everywhere" answer given with the move was lost.

## 0.59.0 - 2026-12-09

Automatic health checks for a league and its teams, long deletes and saves that show they are
running instead of freezing the page, and a round of fixes on the channel group pages and the
IPTV output.

**Added**

- A league page has an Automatic health checks card. A league, or a team in it, can have each
  followed game's channels checked as soon as the guide lists the game, and each channel that
  starts carrying it later, until the game has what it is set to: a number of channels, every
  channel, or enough working channels on enough accounts. These checks run after any other
  check and never stand in for the check just before a game. (#194)
- A game's health check can skip channels checked in the last so many hours, 24 to start, so
  checking one game several times a day reaches the channels it has not looked at lately. The
  dialog counts what it will skip, and the check's summary says how many it skipped.
- The Category filter in channel search folds away the categories the search has nothing in,
  behind one line that says how many, with Show them to bring them back.

**Changed**

- Delete missing channels, every EPG source change (delete, move, stop using, follow again) and
  saving or switching a hide rule now run as jobs with a busy toast that counts as they go. Delete
  missing channels commits a few hundred channels at a time, so a large delete no longer locks
  out the scheduler or a recording starting at that moment.
- Saving a hide rule writes only the channels whose answer changes, which took one large install
  from 10 seconds to under 3.
- Deleting an EPG source shows the same preview of what moves as reordering sources does.
- The Channel Groups list shows one line per channel when a group is opened, with the accounts
  that carry it beside the name, matching the group's own channel count.
- When a recording or an IPTV output play gives up on a feed for running faster than real time,
  the event now names the video frame rate over that window and ffmpeg's last progress line.

**Fixed**

- Saving a channel group's Settings dialog no longer resumes a paused recurring check, puts back a
  skipped run, or fails while the check is running.
- Test now on the Channel Groups list, and Run it now when cloning a group, no longer drop a
  one-time schedule without asking.
- A Test selected run held back by a recording about to start came back as a run of the check's
  whole channel list.
- The Add matching channels dialog let no one add a channel measured at another format, which a
  group has allowed for some time.
- A group's page marked every unchecked channel "not monitored" while its banner counted fewer.
- A group's page offered Remove from Guide after the group had already left the guide, counted
  hidden picks as selected while a filter was on, and treated a failed formats request as every
  channel being untested.
- Group suggestions no longer pair channels on a guide id that a provider put on many unrelated
  channels, or one the user told ChannelBin to ignore.
- A health check's run log no longer says no copy on another account can take a test for every
  failure, including channels that have no copies.
- An IPTV output play running when ChannelBin stops now appears in Recent plays and counts toward
  account usage and its login's watched time.
- An IPTV player changing channel to a channel group or a sports channel read its own old play's
  connection as the account being full.
- An IPTV output play that ended while its launch was still waiting for a connection left that
  connection held by nobody.
- A searched IPTV output category's page could redraw older rows over a change just saved, and a
  count on its history line now lists the channel groups it names beside the channels.
- A database upgraded from before the IPTV output arrangement straight to a current release now
  puts its categories on Manual, keeping the order players already have.
- Picture in picture: saving a new size for a channel being watched no longer feeds the running
  combiner frames of the wrong size, and after swapping the two pictures the big one stays the
  one asked for first.
- The Dashboard's Watching now showed an ended play's time since it started instead of its
  length, kept ended plays however old, and never updated itself.
- A channel deleted while sports matching ran stopped the whole run.

## 0.58.0 - 2026-12-07

A health check started while another one runs can now wait its turn, a game's health check
reaches a game that is already over, and a long list of fixes across the IPTV output, picture in
picture, the TV Guide and Settings.

**Added**

- Starting a health check while another one runs offers "Wait and run it after" instead of saying
  no. The check waits in line and starts by itself when the tester is free, first come first
  served. A waiting check shows on its own page and at the top of Jobs, with Cancel run.
- A game's health check can stop when it has checked all eligible channels.
- A game that is over can be checked again, on the channels that carried it when it started.

**Changed**

- A game that is over keeps its health bar, quality badge and best health, over the channels that
  carried it at its start, instead of losing them when its last listing ends.
- A game's check page shows how far its check was set to go under the Summary bar, instead of the
  check's whole write-up.

**Fixed**

- Three ways a health check could end up never running with nothing saying so.
- Channel logos show on a ChannelBin served over https with no mixed-content warnings, including
  logos a provider serves from a bare IP address: pages now load every logo through ChannelBin's
  own address.
- A health check calls a screenshot solid color only when nearly all of the full-size picture, in
  color, is one color. It was judged on a small gray copy and flagged real pictures.
- The Search page opens faster: counting missing and hidden channels took most of its load time.
- An IPTV output play could be left live with no stream behind it after an unexpected error, and a
  connection given back when a channel's card or waiting screen failed to start went unannounced.
- Picture in picture: a combiner that never sent anything no longer restarts forever, a queued
  rebuild no longer cuts the channel card's clip, and a changed picture no longer keeps the old
  source's failed channels.
- An IPTV output login sent to channels outside its own accounts, a waiting play ended for its
  login's own accounts, and a preview no longer raise a "nothing to play" alert.
- A recording that gives up after a stall no longer counts a refused login as possibly the
  stream's fault.
- A game's health check that met a deleted channel skipped every other channel on that account.
- Deleting an account could leave a "kept off games" answer on a channel that no longer exists.
- A channel group's check tallies missed a test that ran on another account's copy of a channel.
- Saving Settings could switch the MCP server on or change its key or scope. Only the AI MCP page
  can now.
- Settings' Game check profile choice could never be saved.
- EPG Manager's Use button for a source judged the source's reach by the UTC day and skipped
  channels the page had listed.
- The record dialog could schedule a recording twice on a double click, and show a late answer on
  the next program.
- TV Guide tooltips showed escaped characters.
- On a phone, Hide channel in the channel page's menu did nothing, and the toast after hiding or
  showing a channel was lost.
- A write request whose body was not a JSON object answered with a server error instead of a
  plain refusal.
- About thirty smaller fixes in channel search, the TV Guide, EPG Manager, picture in picture and
  the IPTV output.

## 0.57.0 - 2026-12-05

ChannelBin now treats one IPTV provider's stream as one channel, whichever of your accounts
carries it. A health check tests it once, a recording or a channel group falls back to another
account's copy before it gives up on the channel, and a game's health check has a page of its own.

**Added**

- A recording records the same provider stream through another of your accounts when its own
  account cannot carry it at the start (no connection free, blocked or switched off), and moves to
  another account's copy when its feed dies, by whose fault the failure was: an account's trouble
  moves it and keeps it moving, and a stream that is itself down is tried on one other account at
  most. The recording says which account it used and why. "Use another account's copy of the same
  stream" in Settings turns it off. (#97)
- A channel group records a member through another of your accounts on the same IPTV provider
  before it moves to a different channel, at the start and after a dead feed. Channels in one group
  that are the same provider stream count as one member, and a stream that is itself down takes all
  of its copies out of the group together.
- A game's health check has a page, laid out like a channel group's: the game's channels in the
  order a recording takes them, each with its latest result, the check's progress and Stop while
  it runs, and a summary of its last pass. Test selected and Wrong match work on ticked channels,
  and Record sits beside Run a health check.
- Wrong match on a game and Move to another channel on Watching now ask why, and how far or how
  long to avoid the channel: this game, its league, its sport, every game, try it last everywhere,
  hide it, or just this play, and on which accounts' copies. The answer applies to every listing it
  covers, now and later, and shows with an Undo on the game and on the channel's page. (#72)
- Remove selected on a channel group's page: tick channels, confirm once, and they leave the group
  together.
- A user guide section on accounts, hosts, logins and providers: when to add one account with
  several logins, when to add separate accounts on one provider, and what putting accounts on a
  provider gets you.

**Changed**

- A health check tests each provider stream once, on whichever account's copy can take the test,
  instead of once per account. The other copies show that result and name the account it ran on.
  A failure that could be the stream's or one account's gets one more test on a different account
  to tell which.
- What a stream did (it played, its picture quality, the provider's offline clip) moves the health
  score of every account's copy of it. A refused login or a stream server that cannot be reached
  moves only the account it happened on.
- A channel group's page shows one row per channel: a channel several accounts carry is one row,
  with the account a recording starts on and "+N more", and the accounts the group falls back to
  are listed as auto backup. Group sizes on other pages count channels the same way.
- A channel group's page, and the TV Guide check's, show each channel's latest health test from
  any check, and name the check when it is not the page's own.
- When an IPTV output play's channel dies, the play judges the failure the way a recording does:
  an account's trouble goes straight to another account's copy, the stream's own trouble tries no
  copy, and a stream found down on two accounts is not tried on a third.
- Every count of how many channels carry a game counts provider streams: one stream on four
  accounts is one channel. The listings dialog shows one row per stream, with a pill for each
  account carrying it.
- Adding a channel to the TV Guide, a guide row's "Duplicate of" tooltip and Review Duplicates on
  Search Channels recognize another account's copy of the same provider stream, not only an
  identical URL.

**Fixed**

- Remove, Force cancel, Remove schedule and Skip next run on a channel group's page open their
  confirm dialogs again.
- Add to Guide on a channel's page asks about a duplicate stream instead of doing nothing.
- A channel group's table is narrower on a laptop: a status's notes wrap instead of widening the
  column.
- On a phone, a tooltip opened by a tap no longer stays over the dialog the tap opened.

## 0.56.0 - 2026-12-04

The IPTV output can now have dynamic categories based on saved searches, each with a bar a channel
has to clear and a health check of its own. The Arrange page is now Channels on the IPTV output,
and a channel the output plays can use another account's copy of the same stream.

**Added**

- Dynamic categories on the IPTV output, based on saved channel searches. Choose "Make an IPTV
  output category" on Search Channels; ChannelBin runs the search again after every account sync
  and guide import, every hour and whenever the search changes, and every channel it finds is sent
  to players whether or not it is in the TV Guide. The category's page shows the search, what it
  finds and every channel it has matched, and any one of them can be left out.
- A History card on a dynamic category's page: one line for each refresh that changed anything,
  each count opening Search Channels on exactly those channels. A login's channel list can pick a
  dynamic category whole, so the login also gets the channels that join it later.
- A bar for a dynamic category: passed its last health check, a health score of at least a number
  you choose, a picture of at least 720p, 1080p or 2160p, in any mix. A channel under the bar is
  held back with its reason and comes back on the next check it passes. Each dynamic category has
  its own health check, with a schedule, Check now and an estimate of how many nights a full pass
  takes.
- A dynamic category can hold a channel group. Players get the group as one channel that plays
  the group's best member and fails over when a stream drops. Add a group by hand from the
  category's page, or let a search that folds group members bring it in by itself.
- Team and league badges as the icons of ChannelBin's sports channels on the IPTV output: a team's
  channel shows the team's badge and a league's numbered channels show the league's, from
  TheSportsDB. A switch, on by default, turns them off. (#210)
- A Watched column on the IPTV Output page's Logins card: each login's total time watched through
  ChannelBin, and when it last watched, or "Watching now".
- Sort the IPTV output's categories (Manual, Name, Date added, Date changed) and a category's
  channels (In provider's order, Manual, Name, Date added, Health score), and hide a category from
  every player.

**Changed**

- The Arrange page is now Channels on the IPTV output. Every category is one row of a list like
  Channel Groups, with its kind, its counts, its channel numbers, a switch, arrows and a menu.
  Each category has its own page with a sortable channel table, Columns and + Filter, and cards on
  a phone, where each channel is turned on or off, previewed, renamed and moved. The IPTV Output
  page's Channels card is now a summary with a button to this page.
- A channel on the IPTV output plays from another account's copy of the same stream on the same
  IPTV provider when its own account's connection is busy, moves to a copy when its stream dies or
  a recording takes the connection, and says which copy it played and why. This holds for a guide
  row and a dynamic category's channel, in proxy and redirect mode alike.
- A sports listing that opens up to 30 minutes early for the pregame and runs through the game now
  counts as carrying it, so Record, rules, the sports channels and a recording's failover can use
  it. In one NFL game this took the channels to record from from 2 to 113.

**Fixed**

- The channel page no longer says "No EPG channel ID is set" for a channel that gets its guide
  from a key you set or a name match you accepted. The source already in use now offers "Always
  use this source" instead of "Use this source". (#204)

## 0.55.0 - 2026-12-01

Check a game's channels, see how they did and make a channel group from them, all from the sports
pages. A game now shows one channel count everywhere, and a channel the IPTV output played without
trouble gains health score.

**Added**

- Run a health check on a game's channels, set up like a channel group's: pick a health check
  profile and how far it goes (a number of channels, until enough work at the league's recording
  quality, or until enough work across accounts). Start it from the game's row on its league page,
  a followed league's menu on Sports Schedules, or the foot of the game's channel list. Game checks
  now spread across accounts instead of waiting out each account's pause in turn. (#190)
- A one-line summary of a game's live channels on its league page, and for each followed league's
  next game on Sports Schedules: how many passed, failed or have not been checked, whether any that
  works is at the league's recording quality, and the best health score among them. (#191)
- Make a channel group from a game's channels, from the same three places. Any channel group can
  now have a delete date, and a group made from a game can be set to go when the game ends. The
  delete waits for a running check or recording, and keeps a group a scheduled recording needs.
  (#192)
- Choose the health check profile and how far the automatic check of a game's channels goes before
  it starts: a default under Settings, Health Checks, and a league's own choice on its Game time
  settings card. (#193)
- A channel an IPTV output play stayed on for at least 5 minutes, and left for a reason that says
  nothing against the feed, now gains health score the way a finished recording gives it. Until now
  a play could only lower a score. (#188)

**Changed**

- A game shows one channel count everywhere: the channels a recording, a rule, a sports channel
  and a health check would take it from. Its league page leads with that count and names the wider
  one beside it, and every live count now starts with "Live".
- The dialog behind a game's count lists the channels a recording takes first, with their health
  check summary, then every other channel that names the game, grouped by kind and each counted
  once so the groups add up to the page's numbers.
- A league's numbered sports channels are one choice in a login's Choose channels dialog and one
  row on the Channels on the output card, covering every number the league has now or adds later.
  A followed team's channel and the league's Up next channel are still their own.

**Fixed**

- A game's health check, its channel list and its automatic check no longer find no channel at all
  when the guide's start time for the game came from an earlier run of weak matches.
- A game's start time follows the listings at TheSportsDB's time when enough channels carry them,
  even in a league whose times have not yet been seen to match the guide, instead of a larger group
  of listings a few minutes off.

## 0.54.0 - 2026-11-30

Compare the EPG sources an account reads, and fix what they show, from the EPG Manager. Plays on
the IPTV output now give up on a bad feed for the same reasons a recording does, and recordings
catch a feed that keeps sending the same video again.

**Added**

- The EPG Manager compares the EPG sources an account reads, or every account on an IPTV
  provider, side by side: how many channels each covers and covers alone, how far ahead it
  reaches, how full its listings are and how often it agrees with the others, with a star on the
  best of each row. To do lists what the EPG check found, worst first, each with its fix.
  Channels lists every channel two or more sources cover, with their listings side by side, and
  pins a selection to one source. How far ahead shows each guide day by day, and the similarity
  scan is its Similar schedules tab. Moving a source earlier or later first says whether the
  guide gets better, worse or mixed, and every change is confirmed first. (#92)

**Fixed**

- An IPTV output play no longer shows the same few seconds over and over when every reconnect
  gets the same video back: it moves to another channel and says the provider kept sending the
  same video again. A recording of such a feed restarts its capture and names the reason. (#179)
- An IPTV output play now leaves a channel that races ahead of live, playing old video from the
  provider's buffer, the same check a recording makes. (#181)
- An IPTV output play now leaves a channel whose picture stops while its sound keeps playing.
  (#182)
- The provider's "channel offline" clip is no longer played on the IPTV output: the play moves on
  and says so. (#183)
- A failover no longer moves to another copy of the stream that just died. Copies are tried
  after every other channel, and the play says when one is all that is left. (#184)
- On an account that allows one connection, working channels are no longer ruled out right after
  a channel drops: the next channel on that account waits about four seconds for the provider to
  let go. (#185)
- A sports channel no longer stops when every channel showing its game fails. It goes back to its
  waiting screen and tries the game's channels again after 1, 2, 5 and then every 10 minutes, as
  a recording of the game does. (#186)
- A channel an IPTV output play has to leave because its stream went bad now takes the same
  health score hit a recording gives it, and its Activity Timeline says why. (#187)
- The small window of a picture-in-picture channel plays smoothly at its own speed, instead of
  stepping forward with freezes in between or sitting on "Reconnecting" when the provider sends
  the stream in lumps.

## 0.53.0 - 2026-11-29

Connect an AI app to ChannelBin and ask it what happened: why a recording failed, what is on
tonight, whether a channel or an IPTV provider account is working. Also one public port for
every service, each switched on there by itself.

**Added**

- An optional MCP server, so an AI app such as Claude Code can read from ChannelBin with a key.
  It is off by default and read-only: nothing an AI app sends can change a recording, a setting
  or anything else, and none of it is loaded until it is turned on.
- An AI app can troubleshoot your recordings: list what recorded, failed or was cancelled in a
  time window, read one recording's whole story (ChannelBin's own account of it, every event,
  and why each piece of the capture ended), and read a support summary with every password and
  stream address removed.
- An AI app can also search the guide with the Channels page's own search, see how each
  channel's latest check went, see each IPTV provider account's sync, connections and health,
  read why a channel has the guide it has, and read the recent log with every address cut.
- A new AI MCP page under Setup turns the server on and off, makes its key (shown once, only a
  hash is kept), and shows what to paste into each AI app with ChannelBin's address filled in.
  Its History lists every connection, every read and what it asked, refused requests counted
  per address, and every change made on the page, kept for 30 days. A notice says when an AI
  app with an old key keeps being refused.
- The MCP server can be reached from outside your home network through a reverse proxy, by
  switching it on for the public port. An address that sends 10 wrong keys in 15 minutes there
  is locked out for a while, longer each time. claude.ai and ChatGPT cannot connect to an
  address on a home network, and the page says so.

**Changed**

- The IPTV output's public port is now one public port for every service, set in Settings,
  Integrations, Public port, with a switch for each service. Both switches start off, so
  setting the port puts nothing on the internet by itself, and turning one on or off needs no
  restart. A setup from before keeps working: its port moves over and the IPTV output stays
  switched on there. In config.yaml these settings now live in a `public` section, and the
  upgrade moves them. A Readiness check names a port that is open with nothing switched on.

**Fixed**

- On a phone, a notice with a button beside it (on the IPTV Output page, on a rule, and when
  making a group) no longer squeezes its sentence into a narrow column.

## 0.52.0 - 2026-11-29

Arrange the IPTV output the way you want it, for everyone or for one login, and replace a
channel your playlist dropped with the one that took its place. Game recordings check their
channels before they start and move to another channel when one dies. Also hardening for the
IPTV output's logins and public port.

**Added**

- A new Arrange page for the IPTV output. Give a channel, a channel group or a category a name
  for the output only: every IPTV player shows it in the channel list, the categories, the
  playlist and the guide, while the rest of ChannelBin keeps the real name.
- The Arrange page also sets where things sit: move a category up or down, move a channel or
  group into another category, make and delete categories of your own, and set the order of
  the channels inside each category. The channel numbers players get follow your order; the TV
  Guide keeps its own. A category keeps the same id after any change, so players don't lose
  track of it. (#81)
- One login can have its own arrangement: its own names, categories and order. It keeps only
  what differs, so it follows everyone's arrangement everywhere else, and each difference can
  be put back on its own.
- A login can get every channel except the ones you pick, so a channel added to the output later
  reaches it without editing the login.
- Your own IPTV output login is now one row on the renamed Logins card, moved there with the
  same username and password, so no TV has to be set up again. It has its own stream limit, and
  two switches that only apply on the web UI's port: play straight from your IPTV provider at
  home, and be told the whole reason a play is refused.
- A Replacements page lists each channel a group or the guide still holds that the account's
  last sync stopped listing, beside the channel carrying the same stream. Accepting one puts the
  new channel in the old one's place in every group with the same switches, carries over the old
  one's settings, and can count the old channel's health history. The menu and the Dashboard
  show how many are waiting, channel and group pages and the TV Guide mark these channels,
  channel search can filter on them, and an IPTV player with the old channel saved plays the
  new one.
- Two hours before a game recording, ChannelBin checks the channel it will start on and the
  other channels carrying the game, in the order it would move along them, and checks again 20
  minutes before if too few work. A recording whose own channel failed moves before it starts.
- Channel it would use now opens a game's channel list: every channel carrying the game in
  order, with its health score and latest check, and a Check channels button. A game
  recording's page shows the same list. Each league chooses which of its games are checked on
  their own.
- Each league chooses the quality its games are recorded at and played at on the IPTV output,
  on its Game time settings card. (#154)
- A login can carry the host names of the reseller who sold it, and its streams go out on its
  own host on every account holding it, so one account can stream through logins from two
  resellers. A login's host that stops answering is flagged on every account holding it.

**Changed**

- Trusting a reverse proxy is set per port: the web UI and the IPTV output's public port each
  have their own switch, and Settings takes a list of your proxy's addresses. A proxy that works
  today keeps working after the upgrade, and ChannelBin flags the setup while the list is empty.
  Wrong logins from many addresses at once raise an alarm on the IPTV Output page.
- Each lockout after repeated wrong passwords is longer than the last for the same address,
  from 5 minutes up to 24 hours, on the web login and the IPTV output. The IPTV Output page says
  how long each address is out for and clears one address at a time.
- An IPTV player on any login but your own is told only what kind of refusal it got, not the
  full reason, which can name your pages, settings and folders.
- A support bundle leaves out every IPTV output login's username and every internet address.
- The IPTV output's guide, playlist and channel list are built at most once a minute for each
  login's channels, so many players asking at once no longer slow every page.

**Fixed**

- A game recording whose channel dies moves to the next channel showing the game live, in or
  out of a channel group, and no recording gives up on a dead stream while its window is still
  open. (#152)
- A stream that slows to a trickle counts as stalled: an IPTV output play moves to another
  channel instead of holding a frozen picture, and a recording restarts its segment. (#153)
- A player's HEAD request on a stream address no longer starts a play that holds a provider
  connection.
- The access log no longer shows an IPTV output login on redirects, wrong logins, missing
  pages and other answers that were not a plain success.
- An over-long id in a stream or logo address is refused instead of answering with an error.
- Removing duplicate channels keeps each group member's switches and place.
- The menus on an account's Hosts, Logins and EPG sources tables use the normal font.

## 0.51.0 - 2026-11-26

The IPTV output can be shared: logins for other people, each with its own channels and
accounts, and a port that serves only the output so a reverse proxy can put it on the
internet. Also fixes to recording starts, connection counts and sports.

**Added**

- The IPTV output can have logins for other users, on a new card on the IPTV Output page.
  Each gets a name, a username, a generated password, an on/off switch and a limit on streams
  at once. Their plays always go through ChannelBin, so your IPTV provider's login never
  reaches their player, and Watching now, Recent plays, the Dashboard and the log name the
  login each play came in on.
- A login for another user can get every channel on the output or only the channels you pick
  for it. Its player lists just those, numbered from 1, with a guide for just those, and
  taking a channel out of the list ends their play of it.
- A login for another user can be tied to IPTV accounts of its own. Its player lists only the
  channels on those accounts, and failover and every other change of channel stay on them. A
  recording still takes the connection from any of these plays.
- ChannelBin can open a second port that answers the IPTV output and nothing else, so a
  reverse proxy can put the output on the internet while every page, setting and the API stay
  on your home network. Every play on that port is relayed. The README has nginx and Caddy
  examples.
- The IPTV output's login locks an address out after repeated wrong passwords, on both ports,
  and the IPTV Output page lists locked-out addresses with a button to clear them.

**Changed**

- The example compose file and the Unraid template map the IPTV output's public port (38517)
  by default. Nothing listens on it until the public port is set in Settings.

**Fixed**

- After a restart, a recording that moves to another account keeps its connection counted,
  and no longer gets a "Start deferred" note while it is recording. (#125)
- An account no longer reads as full with nothing using it until ChannelBin restarts. (#126)
- A scheduled recording whose start could not be set up is set up again, by the sports check
  for a followed game and by a new check every five minutes for everything else, instead of
  waiting for a restart. The new check is on the Jobs page as Recording Start Check. (#127)
- A scheduled game on a group of local stations names a station showing that game, not a
  different one. (#128)
- Changing a running recording's end time logs the old and new times in your timezone, not
  UTC. (#129)
- The Dashboard's Watching now card names each play by its channel's name, as the IPTV Output
  page does, instead of an internal label. (#124)
- With "Behind a reverse proxy" on, an IPTV player changing channel on a full output ends its
  own old play and starts the new one at once, instead of waiting on a player that holds the
  old connection open.
- After a restart during a game, a sports channel also tries the channels whose listing of the
  game has just ended, instead of giving up when the few still listing it are down.
- When the guide and TheSportsDB list a game at different times and the sports channels go by
  TheSportsDB, the sports channel's guide, Start broadcast and the Up next pages follow the
  time the game actually plays.
- A league followed only through a team shows only that team's games on the Up next channels.
- Cover both no longer schedules a second recording that ends before it starts when nothing of
  the game's window is left before the first recording.
- Changing a followed recording to a profile with different padding moves its Cover both
  second recording to the same padding.
- A Supercars race listing that numbers the race by its place in the weekend ("Race 3")
  instead of the season matches that race.
- The IPTV output's channel logo address no longer writes its login into the access log.

## 0.50.0 - 2026-11-25

Lots of EPG source changes and fixes: guides that continue into the next source, sources a
whole provider shares, a scorecard and findings for every source, and a reorder that shows
what it would change. Also fixes to host checks, picture-in-picture and recordings.

**Added**

- A channel's guide no longer stops where its first EPG source stops. It carries on from the
  next source the account reads, wherever that source runs further and its listings agree,
  and the channel page says where each part of the guide came from. (#94)
- An EPG source can belong to a provider instead of a single account. Every account on the
  provider reads it, and each account follows the provider's order of sources or keeps an
  order of its own. (#95)
- Moving an EPG source up or down, or turning one off, shows what it would change before it
  runs.
- An EPG source can carry the date its paid subscription ends, with an alert a week before
  and another on the day. (#96)
- Each EPG source an account reads has a scorecard: how many channels it covers and how many
  only it covers, how much detail its listings carry, how reliably it refreshes, how many of
  your followed sports games it would match, and which source serves each channel best.
- The EPG check says what each account could improve, such as channels with no guide that a
  source would fill or a source that adds nothing, and the Dashboard flags accounts with
  channels showing no guide or the wrong one. The Name matches page can accept every match
  at once.
- The Accounts list and each account's page say how far ahead its guide runs.

**Changed**

- Comparing two guides recognizes one program listed under two names (accents, punctuation,
  an episode title used as the title, small spelling differences), so filling a guide, the
  scorecard and the guide comparison all match more listings, in about half the time.

**Fixed**

- When a provider gives one guide id to unrelated channels, the account's EPG sources card
  says so and lets you stop using that id for those channels in one step, instead of every
  one of them silently showing another channel's schedule. (#93)
- Supercars race listings match their race on a weekend with a race every day, so a rule
  records them and the sports channels play them.
- A followed game's recording that is waiting for a free connection keeps its place in line,
  instead of being moved to "now" again on every sports check.
- A recording due to start while ChannelBin was restarting no longer stays Scheduled with
  nothing to start it if its late start hits an error.
- An error while measuring a recording's picture and sound gaps no longer leaves it stuck on
  Analyzing.
- Deleting a channel clears it from the recordings made from its guide, so a channel added
  later with the same id is never mistaken for it.
- A host check no longer reports a host as answering when it skipped it because a stream was
  using it. (#112)
- One failed lookup no longer leaves a host on "Doesn't resolve" after later lookups find it.
  (#113)
- The "active host isn't answering" warning comes down when the host or the account is
  removed. (#114)
- A backup host on an https account is checked over https, not marked down on port 80. (#111)
- Deleting a channel or group removes it from any picture-in-picture channel showing it, so
  a channel added later can never take its place. (#116)
- A picture-in-picture swap or layout saved while a TV is tuning in reaches that TV. (#117)
- A picture-in-picture channel whose picture freezes after it starts is restarted, instead of
  showing nothing while listed as playing. (#118)
- A picture-in-picture window no longer goes back to "Reconnecting" after it has already said
  a recording took its connection.
- Malformed requests to the picture-in-picture and sports pages' actions are refused with a
  message instead of a server error.

## 0.49.1 - 2026-11-23

The TV Guide's program chooser opens one at a time.

**Changed**

- The test workflow runs the suite once for each change, instead of up to four times over the
  same files.

**Fixed**

- In the TV Guide, the program chooser replaces its own open sheet instead of stacking another
  on top of it, and opens nothing while a dialog such as Record is already open. (#80)

## 0.49.0 - 2026-11-23

Picture-in-picture channels, and GPU decoding on by default.

**Added**

- Picture-in-picture channels on the IPTV output. Pick what the big and the small picture
  show (a game, a channel, a group, or a search by name), and an IPTV player lists it as a
  channel with its own number, guide and an optional swapped copy.
- When a recording needs a connection a picture-in-picture channel is using, the small
  picture gives way first and comes back on its own. The setup dialog says what each picture
  would play from and how many connections it costs.

**Changed**

- Each numbered sports channel on the IPTV output carries one game per day, so tuning back
  to a game in overtime, or in early for the next one, lands on the right game.
- Converting a recording decodes on the GPU whenever the GPU encoder is set up, including
  recordings whose picture size changes partway, and a recording says why when it could not.
- Try re-encoded in Preview and Play decodes on the GPU too. If the GPU decode fails, it
  restarts once on the CPU and says so.

**Fixed**

- A sports channel already playing a game moves to another channel carrying it when its
  channel fails, even after the game's listed end, instead of stopping.
- A sports channel or game recording on a group of local stations takes the game only from a
  station whose guide shows it, not the group's best station showing another city's game.
- A game listed on more than 1,000 channels can be played and recorded.
- Sharing a login with an account whose playlist already lists it works again, and the two
  accounts count it as one connection.

## 0.48.0 - 2026-11-21

Switch off or test an account's hosts and logins, and move a player off a bad channel.

**Added**

- An account can test-play a few of its channels, from its menu or right after its first
  sync, and says whether a failure was the account's (a refused login, an unreachable server)
  or just channels that were not on. (#67)
- Every host and login an account uses, including the ones its playlist carries, has a Use
  switch. ChannelBin streams only through the ones left on, and the account and channel pages
  say which host and login the next stream will use. (#69)
- A single login can be blocked on its own, on every account that holds it, while new streams
  go through the account's other logins.
- An account can be blocked until you unblock it, with no end time.
- Every listed host can be checked properly: looked up, connected to and sent one plain
  request, each step timed. Checks run one host at a time, a minute apart, and a host swap
  picks one that answered last time first. (#70)
- Watching now has Move to another channel on a channel group or sports channel play. It
  switches to the next best channel and ranks the one it left last until you set it back.
  (#71)
- The Accounts pages show how long each account spent streaming to IPTV players, beside
  Recorded time. (#76)
- Picking an account on Hide Channels lists every rule that reaches it, with its matches
  counted on that account alone. (#68)

**Changed**

- Timed account blocks are no longer capped at 24 hours.

**Fixed**

- Changing the end of a recording that is already running moves only its stop time. It no
  longer schedules the start again, or deletes a retrying recording's pending retry or a
  paused recording's resume. (#59)
- A game named only in a listing's description, the way some providers list every local
  station's game, is found on that channel, including teams with an initial in their name.
  (#78)
- Importing a very large guide no longer holds the database long enough to make a scheduled
  job fail.
- The channel page's stream URL matches the one Copy hands out.

## 0.47.0 - 2026-11-20

Record games no guide lists, and the right word for each sport.

**Added**

- A game's recording says in its events why its channel was picked out of every channel
  carrying the game, and a sports channel on the IPTV output says the same when it starts
  playing one. (#55)
- Soccer, tennis, rugby and cricket say "match", everywhere a league's events are named. (#61)

**Fixed**

- A game with no guide listing, carried only by event channels, can be recorded on
  TheSportsDB's time however far off it is, instead of only from 24 hours before. The
  recording moves with TheSportsDB if the game is moved before it starts, and a greyed-out
  Record names the one reason it has no start time. (#62)
- Every motorsport league says "race" instead of "game" on its page, its rules, its
  recordings' events and its sports channels on IPTV Output. (#56)
- A school TheSportsDB names with a state abbreviation, like Miami (OH), is found in a listing
  that spells the state out. (#64)
- A practice listed as P1, P2 or P3 matches that practice instead of being read as the race.
  (#65)

## 0.46.0 - 2026-11-19

Settings that explain the proxy and address, and where a recording's picture or sound goes
missing.

**Added**

- Each recording's event log says where the picture stopped while the sound played on, where
  the sound stopped, and where nothing was recorded on either track, with when and for how
  long.
- Behind a reverse proxy is a switch in Settings, with a Test button that, opened through the
  proxy, says whether turning it on would work and whether the proxy is safe.

**Changed**

- Settings leads with ChannelBin's address, with examples and a plain note that it only changes
  the address ChannelBin hands out and cannot lock you out. The port and host rows say why they
  stay in config.yaml and how to fix a bad value.
- The "ChannelBin's address is not set" notice on IPTV Output can be hidden.

**Fixed**

- A recording profile made after a page loaded now shows in the Record and Edit dialogs without
  a reload. (#53)
- Changing the profile while editing a scheduled recording now moves the start and end to the
  new profile's padding, and says so when the times were set by hand and are kept. (#52)
- Edit recording's events give the old and new times in your display timezone instead of UTC.

## 0.45.0 - 2026-11-19

Preview ChannelBin's own channels, and follow a few teams of a league.

**Added**

- Preview on every channel group, sports channel and Up next channel on the IPTV output plays
  in the browser exactly what an IPTV player gets, waiting screen included, and follows the
  play when the game comes on or it changes channel. A channel group's own page, and the
  channels the sports pages name for a game, can be previewed too.
- Add league or team can follow a few teams of one league instead of the whole league, and
  Change teams uses the same team picker.
- Channel it would use, beside Record on a league page and on the IPTV Output page's sports
  rows, says which channel a game would record and play from if it started now.
- A sports channel plays a game that only an event channel's name mentions, from the same
  channel a recording would use.

**Changed**

- A channel group's play on the IPTV output starts on an account with a connection free. When
  a recording needs that connection, a group's or sports channel's play moves to another
  channel with a connection free instead of being cut.
- A recording takes the connection of an account an IPTV player is watching on only when no
  account with a free connection carries the channel.
- Go live now is renamed Start broadcast and Stop broadcast, with a tooltip saying how long
  before a game a sports channel goes on air by itself.
- Recent plays on the IPTV Output page and a game's listings dialog link each channel to its
  page and show the account it is on.
- An auto-record rule recording from an event channel's name ends later when TheSportsDB moves
  a game that has already started.

**Fixed**

- A sports channel plays the channel Record or an auto-record rule would record the game from;
  the two could pick different channels.
- A game's listings dialog no longer runs off the side of a phone screen when a channel has a
  long name.

## 0.44.0 - 2026-11-18

Up next channels and game times you choose.

**Added**

- Up next channels on the IPTV output: ChannelBin's own picture of the coming games, one for
  everything followed and one per league, showing where each game is on. They use no IPTV
  provider connection.
- Each league chooses which time a game goes by when TheSportsDB and the guide disagree:
  TheSportsDB, the guide, or Cover both, with a default on Sports Schedules.
- A recording made by an auto-record rule or a league page's Record moves with that time when
  a game moves, and one already under way ends later when a game runs late.
- Motorsports: practice, qualifying and sprints match as their own events, and an auto-record
  rule records them when its Practice and qualifying switch is on.
- Each league page shows the words and lengths that keep a guide listing from counting as a
  game, and lets you change them.
- EPG Manager, Sports Schedules and IPTV Output carry a Beta mark.

**Changed**

- A league's sports channels with no game in the guide days sent are left out of the IPTV
  player's channel list, and the guide between games names the next game and its start.

**Fixed**

- Channels on the IPTV output carry their logos.
- A game's start goes by TheSportsDB's time and live listings, so replays on many channels no
  longer pull a live game to the wrong time.
- A game TheSportsDB moves after it has started keeps its start, so a sports channel no longer
  shows its waiting screen over a game on the air.
- A race's start no longer comes from a support series listing, and a race's side feeds are no
  longer matched in place of the main feed.
- Record on a league page picks the listing at the game's start rather than a moved game's old
  time.
- A play on the IPTV output stopped the moment it started no longer stays live.

## 0.43.0 - 2026-11-17

Recordings move off a full account, and sharper sports matching.

**Added**

- A recording that finds its account with no connection free when it starts now moves to
  another channel showing the same program, on an account with one free, instead of waiting
  and failing when none frees. Channels whose latest health check passed are tried first, and
  a channel on a failing streak never. It is on by default, and can be set in Settings, on a
  recording profile or on the recording itself.
- An auto-record rule, and Record on a league's page, records a game from another channel
  with the same listing when its first choice has no connection free in the recording's
  window, and says on the recording and the rule's history what it passed over.
- A league's page takes a name of your own for a team, for a guide that calls it something
  TheSportsDB does not (`Texas-El Paso` for `UTEP`). Your names are kept apart, so a re-read
  from TheSportsDB never touches them.
- A league's page says how many TheSportsDB calls are ahead of it and about when the next one
  runs, and Sports Schedules says when the last one runs.
- A recording scheduled by hand says which page it was scheduled from: the TV Guide,
  Recordings, Search, a channel's or group's page, a league's page, Record from URL or the
  bulk schedule.
- The user guide covers following a league or team, adding a name the guide uses, and how to
  report a sport that is not matching.

**Changed**

- When a group recording's feed dies, the failover tries a member on a different IPTV
  provider first, then one on a different login, before another copy on the same one. The
  activity log names any higher-scoring member it passed over.
- Tuning in to a sports channel or a group starts on the first channel with a connection free,
  in ranked order, instead of waiting on the best-ranked one, and the play says where it
  started and why.
- Turning a sports channel off, unfollowing its team or deleting its league ends its plays at
  once.
- Calls that find games run before team lookups and images, so a newly followed league gets
  its schedule sooner. Team names are re-read from TheSportsDB about once a week instead of
  once a season.
- An unreadable team badge and a waiting screen that could not be made are shown on the play,
  and a league game moved to another channel number is shown on the league's page, instead of
  only in the log.
- Every page, setting and alert now says "IPTV output".
- On a phone, tapping a cell on the IPTV Output page shows its column's explanation.
- The connection warning when a recording is scheduled counts seats per login, with a login
  shared by two accounts counted once, the same way a recording's start does.

**Fixed**

- A recording whose start hits an error is tried again every minute until its stop time and
  says why, instead of staying Scheduled and later being called missed. One that hits an
  error after it has started gives back its connection and resumes a minute later.
- Stopping or restarting ChannelBin no longer logs errors for jobs that came due as it shut
  down.
- A provider's clock reset some time after a reconnect is no longer reported as that
  reconnect's replayed content, and a reset closed once per stream is one reset whose gap is
  repaired at the join.
- A capture restarted because its picture stopped no longer marks the recording as out of
  step, raises an alert or costs the channel health score.
- A short sound jump just after a repaired reconnect gap is named on the recording instead of
  the file being reported as playing straight through.
- A typed HLS address keeps the quality it started on when the capture restarts.
- After Cancel recording, the TV Guide no longer goes back to showing it as Scheduled.
- Sports matching no longer reads `Texas` in `Texas Tech at Kansas State`, records a game
  named only on a duplicate copy of an event channel from the kept copy, matches college
  football on a new install, and no longer stalls while TheSportsDB answers keep arriving.
- The "not found by name" note on a league's page counts only lookups for games still ahead.
- Adding a category no longer lets a mistimed tap mark a neighboring one as Replays only, and
  says when Replays only arrived on.
- Deleting a channel no longer leaves its id on an auto-record rule's history, Recent plays or
  the EPG similarity scan.
- A malformed number in a request no longer causes a server error.

## 0.42.0 - 2026-11-16

The IPTV Output page, and sports channels for your IPTV player.

**Added**

- An IPTV Output page, last under Channels & guide, gives the details to type into an IPTV
  player, each with a Copy button. It lists every channel the player gets, with a switch that
  takes a channel off the output while it stays in the TV Guide, shows who is watching, and
  keeps 30 days of plays with the reason each one ended, moved or was refused.
- Mixed mode plays channel groups and sports channels through ChannelBin and sends every other
  channel straight to the IPTV provider.
- A followed team, or a whole league as numbered channels, can be its own channel in an IPTV
  player, with a guide of its games from TheSportsDB. Tuning in plays whichever of your
  channels lists the game right now, and moves to another one carrying it if that one dies.
- A sports channel plays from an hour before a game's listing to two hours after it ends, Go
  live now opens a game that starts early, and with no game on it shows a waiting screen with
  the next game in its teams' colors.
- Record and Search programs on a game on its league's page.
- Leagues too big for one TheSportsDB answer, like college football and the NBA, get their
  whole schedule, and schedules fill about six times faster.
- Every recording gets a widescreen background, and a recording profile can pin one.

**Fixed**

- Recordings waiting on conversions no longer hold every background database connection,
  which could keep new recordings from starting.
- A capture restarted because its video stopped is no longer counted as a provider outage.
- A play leaving the waiting screen can no longer start on a connection a recording just took.
- Changing channel at the limit of players at once waits for the old play to end instead of
  refusing, and an HD play is no longer cut by the provider's opening burst.
- Deleting a channel or an account no longer leaves its id on recordings and group events.
- A league page keeps a late game past midnight.
- Sports lookups no longer chase other sports, replays or look-alike team names.

## 0.41.0 - 2026-11-11

Record a league or a team, and name sports recordings from TheSportsDB.

**Added**

- An auto-record rule can name a league, or one team in it, from Sports Schedules. It records
  each game once, from the listing most channels carry, instead of every channel's differently
  worded listing of the same game. The rule's page lists the games it expects, and one alert
  says so when a game a few hours away has nothing to record it from.
- Such a rule can skip a game's replays. A listing that starts well after the game's start time
  on TheSportsDB, or sits in a category you marked as replays, is skipped while the game's first
  airing is scheduled or recorded. A listing ChannelBin cannot place is never skipped.
- Such a rule can turn on Record from event channels: when the guide has no listing of a game
  at all, it records the game from an event channel whose name names it, with a start time it
  can trust.
- Add league or team on Sports Schedules takes a link to a team's page on TheSportsDB, and says
  so when it leaves out a team that no longer plays.
- The filename template takes ten TheSportsDB fields: `{sports:league}`, `{sports:event}`,
  `{sports:home}`, `{sports:away}`, `{sports:season}`, `{sports:round}`, `{sports:venue}`,
  `{sports:city}`, `{sports:date}` and `{sports:start_time}`. The designer offers them from a
  `{sports:` dropdown, and they are filled in from the recording's matched game when its file is
  written. A name you typed yourself is never changed.
- A recording profile with a pinned poster can use TheSportsDB's poster for a matched game
  instead, and keep the pinned image for everything else. It is off by default.
- The score each recording gives its channel's health, 0 to 100, is now shown on the recording:
  in the Health badge's tooltip on the Recordings list and on the recording's page.
- Sports Schedules pages refresh themselves every 30 seconds while open.

**Changed**

- The "Name matched games from TheSportsDB" setting (`sports_data.file_names`) added in 0.40.0
  is gone. The filename template's TheSportsDB fields replace it:
  `{sports:league} {sports:date} {sports:event}` gives the same `League YYYY-MM-DD Event` names,
  best set on a sports recording profile. An install that had the setting on gets an alert
  saying so.
- The format strategies rank each channel on the median of its health checks from the last 14
  days instead of only its latest one, and say how many checks and days they ranked on.
- The health check's "nearly all black" warning counts dark pixels on the full-size screenshot,
  so dim scenes are no longer called black and a station logo alone on black is.
- Sports Schedules' About this page says what the feature is for, and covers rules and the
  filename fields.

**Fixed**

- A league's page on Sports Schedules loads in under a tenth of a second instead of over one.
- Text in a wide card runs the full width of the card instead of wrapping a third of the way
  across.
- A group's Channels table no longer overflows its box when the page's font finishes loading
  late.
- A recording's Artwork row no longer calls TheSportsDB's thumb the poster when a pinned image
  is used.

## 0.40.0 - 2026-11-09

Sports games matched to your guide, Live and New marks, and a player that says what went wrong.

**Added**

- Sports Schedules now connects to your guide. Each followed game says where it is on your
  channels, both in guide listings and in event channels that name the game, such as
  `NHL TORONTO - MONTREAL | Sat 07 Nov 19:05 EST`. A dialog lists every match, grouped by how
  it is worded, with a Wrong match button for a group or a single channel. Where TheSportsDB's
  time and the guide disagree, the game shows both, and every game links to its event on
  TheSportsDB. **Sports Schedules is still a work in progress** and will keep improving from
  release to release; recording a game from its page is not there yet.
- A Matching your guide card on each league page teaches it the names your provider uses for
  the league and ties your categories to it.
- A recording of a matched game shows the event on its page: league, season, round, venue,
  TheSportsDB's start time when it differs from the guide, and why it matched, with Wrong match
  to take it off. Its `.nfo` carries the league and season as a collection, the league as a
  tag, and the event id.
- TheSportsDB's poster and background become a matched recording's media-server artwork, the
  portrait poster as `-poster` and the landscape thumb as `-fanart`, which Plex, Kodi and
  Jellyfin all read. Each image is downloaded once and shared by every recording of the event.
  A new setting turns this off.
- A new Advanced setting, `sports_data.file_names`, names a matched recording's file
  `League YYYY-MM-DD Event`, such as `NASCAR Cup Series 2026-11-01 Xfinity 500`, the shape
  Plex's sports agents read. The recording's page says beforehand what the file will be
  called.
- The guide's Live and New marks are kept on every listing, shown in a program's details, and
  available as a Guide mark filter in Search Programs, which an auto-record rule can use.
- When the browser cannot play a channel preview or a recording, the player shows what the
  browser said instead of guessing, and, with a GPU set up, offers Try re-encoded: a new
  session that decodes on the CPU and encodes H.264 on the GPU so the browser can play it. It is
  never automatic and gives way to any conversion.
- The account page's Activity card shows everything that happened on the account in the last
  30 days, its syncs, the alerts about it and the blocks set on it, newest first, with filter
  chips to cut it to one kind. The same chips sit on a recording's Event log, a channel's
  Activity Timeline and a group's Activity timeline.
- When recordings on two or more accounts of one provider stall within five minutes of each
  other, one alert names the provider, the accounts and the recordings, and each recording's
  events say its stall is most likely the provider's.
- A failed EPG refresh whose kept listings have all run out moves the channel to a source that
  still has listings for it, and an alert names any channel left with no guide at all. The
  Sources card and the channel page say the listings ran out.
- A program whose recording failed shows a red Failed chip in the TV Guide, is still offered
  Record, and links to the failed recording's page.

**Changed**

- Show duplicates is on by default in Search Channels and Search Programs. Hiding them is one
  untick away and the count line says how many that took out.
- The nightly guide cleanup and the Programs index rebuild no longer hold the database for most
  of a minute at a time. The cleanup writes only the difference and compacts the index in
  small steps; another writer waits under a second.
- Applying a config backup always asks for a restart, since a restore can move settings a save
  would have applied live.
- The account block's "Until a time..." field and the one-off health check's time field keep
  the instant they stand for across a DST change. A time in the repeated 1 AM hour says which
  pass it means and can be switched to the other.
- flake8 runs in CI on every push and pull request, before the test suite.

**Fixed**

- With Collapse channel groups on, every Programs facet count (Account, Category, Health,
  Other, Group, Tag) now equals what clicking it returns.
- The Programs "N duplicates" count no longer counts ended airings that ticking Show
  duplicates would not bring back.
- The "no scheduled listings" chip on Search Channels reads as one phrase, "No scheduled
  listings", with a tooltip saying what it means.
- A guide that only repeats a channel's own name in 2-hour blocks is no longer read as
  listings by the sports matcher, which had shown every Sunday NFL game with phantom replays.
- Hidden channels are never matched to a game, in listings or by name, and a hide leaves the
  league page right away.
- A provider's team channels, which list a market's teams side by side, are no longer read as
  games. A name match requires the two teams with only vs, v, at, @, x or a dash between them.
- A league that is not followed says ChannelBin isn't checking TheSportsDB for it, instead of
  "0 games".
- Databases migrated from older versions get the column defaults a fresh install has, on
  `account_hosts`, `account_logins` and the sports tables.
- The account dot in the group suggestion dialog has its size and shows.

## 0.39.0 - 2026-11-05

Sports schedules from TheSportsDB, a Sync All button, and search counts that add up.

**Added**

- A Sports Schedules page under Channels & guide. Follow a league or specific teams and see who
  is playing, when and where, in your own timezone, with a page per league showing what was
  asked for and what came back. Six leagues are offered to start: English Premier League,
  Formula 1, NASCAR Cup Series, NBA, NFL and NHL. Schedule data comes from
  [TheSportsDB](https://www.thesportsdb.com/), fetched slowly and only for what you follow.
  **For now this is read only and informational:** games are not yet matched to your guide
  listings and cannot be recorded from this page. Connecting schedules to the guide and to
  recordings is a work in progress.
- Sync All on the Accounts page. It confirms first, then syncs every account one at a time on
  the server, with a 60 second pause between them, whether or not you stay on the page.
- The notice that search is running without its index has a Rebuild now button, or says why a
  rebuild cannot start right now. The restart banner has a Restart now button on every page.
- A typed Programs search says how many channels match by name but have nothing scheduled, with
  a button that opens exactly those channels on Search Channels.
- A black poster frame is skipped. The next try looks later by `poster_frame_retry_step_seconds`
  (60 by default), up to 5 tries, and the recording's page says which frame was skipped and
  which was used.

**Changed**

- Search Index Repair fixes a stale index on the first check that finds a problem, so a repair
  waits 10 minutes at most instead of 20 to 30. The `search.index_janitor_grace_minutes`
  setting is gone.

**Fixed**

- "Sync N accounts now" on the Readiness check works. It says what it will do, then syncs them
  one at a time.
- Saving a new sync interval moves each account's next sync to match, instead of leaving it
  overdue for hours, and no longer asks for a restart it never needed.
- With "Show duplicates" off, a channel carried on two copies of a stream no longer disappears
  from search when a filter removes the kept copy.
- A channel with no listings no longer counts its placeholder hour slots as programs, on its
  page or in the TV Guide, and says when its row is on placeholders.
- Programs search no longer shows an "N ended" count that disagreed with what "Show airings that
  have ended" brought back. A search whose every match has ended says so, with a link that
  turns that option on.

## 0.38.0 - 2026-11-03

Improved A/V sync with dropping streams, and reconnects now impact the health score.

**Added**

- A recording that runs out of things to try keeps what it captured. A stream that uses up its
  retries, keeps failing restarts or keeps arriving faster than live with nowhere to move now
  ends the capture and joins what it holds into a playable file. The recording says it gave up
  on its list row, its page and the guide, and an alert stays until dismissed. A capture holding
  nothing still fails.
- Picture and sound are compared on every recording, on each segment before the join and on the
  converted file after it. If they end more than 2 seconds apart, the recording gets an alert
  and a note on its page, and its source file is kept.

**Changed**

- The health score counts reconnects inside a running capture, so a channel that reconnects
  often will see its score fall from now on. It also takes 80 off the correction for a recording
  out of step, and a bad correction now weighs what the recording weighs. Two new settings
  control the penalties, `reconnect_penalty_per_hr` and `out_of_step_penalty`.
- Real-time pacing no longer turns itself on. On a feed that keeps dropping it loses video at
  each reconnect. It stays available as a default and per channel.
- A stream that offers several qualities records only the highest resolution, instead of
  fetching and writing all of them. The recording's events say which one.
- A sync writes only the search index rows that changed instead of rebuilding the whole index,
  so search spends far less time on its slower fallback.
- Sorting Search Programs by category, channel or EPG id is about five times faster, and the
  group counts are about 2.5 times faster.
- A finished recording's page no longer wakes sleeping storage to check its files. Clicking Play
  or Download is what finds out if a file has gone.

**Fixed**

- A provider resending its buffer after a reconnect no longer counts as fast delivery, so it no
  longer stops a healthy capture.
- A feed whose video stopped for more than 10 seconds while its sound ran on no longer plays out
  of step for the rest of the file. The gap stays in the file, where the timeline scan reports
  it and the conversion fills it in step.
- A hole left by a reconnect, with nothing actually missing on either side, is closed at the join
  so the file plays straight through. The recording's events say what was closed.
- A segment that declared no video no longer has its sound written into the finished file's video
  track, which left the file short of that sound.
- An HDR recording on the software path is copied rather than re-encoded to 8-bit H.264 that
  still carried HDR tags, which looked banded or washed out.
- A showing across midnight reads "YESTERDAY TO TODAY" in Search Programs, instead of looking as
  if it had already ended.
- A recording with many reconnects no longer stores an event line half a megabyte long.
- A "Retry conversion" menu item that could never work is gone from finished `.ts` recordings.
- Three recording events that claimed more than was measured now say only what was checked.

## 0.37.0 - 2026-11-01

Clearer first steps for new users.

**Added**

- Try it with example channels shows the load as it happens. A progress card at the top of Get
  started follows each step with a progress bar, counts the channels and guide entries as they
  arrive, and gives the health check's verdict. When it finishes, each line links to what it
  made.
- A built-in 4k tag for the UHD and HDR title markers, beside live and new. An upgraded install
  gets it unless it already has a tag of that name or marker.
- Add Account shows what each URL normalization mode does, with a before-and-after table, and
  names the mode Settings currently uses.

**Changed**

- Search Programs (EPG) matches the channel's name by default, as well as the program's title,
  subtitle and description, so a sport whose channels are named for it is found. Auto-record
  rules and saved searches now store their search settings, and existing ones keep matching
  what they matched.
- The Search page has an About this page and a banner when no account exists yet, and the main
  menu starts collapsed there. The When, Time of day and Program length controls are clearer,
  the Channel group filter is now called Group, and Create tag and Create group open in a new
  tab so the search on screen survives.
- The Add Account form is wider, with fields side by side on desktop, and its Settings links
  open in a new tab.
- Account and tag color presets no longer include red, orange, yellow, green or blue, so a
  color never reads as an alert. A fresh install's live and new tags are fuchsia and teal.
- An open About this page panel is as wide as the page's content.

**Fixed**

- A bulk schedule that hits a database error no longer shows the stream URL and login.
- The support bundle no longer carries your OS user name in home-folder paths, and the group
  suggestions API no longer returns raw stream URLs.
- A live preview that ends leads with the provider's answer instead of an ffmpeg exit code.
- A guide URL that serves an M3U playlist is called a playlist, not a truncated or malformed
  XMLTV feed.
- A refused login's note no longer promises another login on an account that has only one.
- Output feed: a second tune-in while another viewer is watching is no longer killed as it
  starts. A stream too big for the buffer at the chosen reserve now says so and names the
  setting to change, instead of blaming the IPTV app.
- A recording that moves to another group member because its video stopped, because of Switch
  channel, or because its account was blocked now counts the reconnect wait as downtime.
- With health data off, the recording page's analysis strip numbers its passes in the order
  they run.
- Check now on an auto-record rule is logged as a check, not as the rule being saved.
- The clock icons on the Search page's Time of day boxes are visible on the dark field.
- The color picker's dot shows only the custom color, and hides when the box is empty.

## 0.36.0 - 2026-11-01

Watch your TV Guide in an IPTV app.

**Added**

- An optional output feed lets an IPTV app such as TiviMate add ChannelBin as an Xtream Codes
  account. The app sees exactly your TV Guide: every channel and group in it, in the same
  order, with the same listings. A group plays as one channel from the member ChannelBin would
  record from, and moves to another member mid-stream if that one dies. A recording always
  gets the provider connection first, and says so on the Alerts page and the recording's
  timeline. Off by default; one switch in Settings, no restart.
- The Readiness check has its own page, under System beside Alerts, and now also checks the
  folders screenshots and live thumbnails are written to.
- Each row on the Scheduled Jobs page says when the job last ran and how it went, so a backup
  that has failed for a week no longer looks like one that succeeded.

**Changed**

- The menu leads with Get started, Dashboard, TV Guide, Search and Recordings, then Channels &
  guide, Setup and System. Setup and System fold, and a folded heading carries any red or
  amber count from the pages inside it. Channel Search is now Search, and Hide Rules is Hide
  Channels. On a phone, the top bar has TV Guide and Search shortcuts.
- The Recordings page has one Schedule recording button that asks how: from the TV Guide,
  from a search, or a manual recording.
- Each page's description sits behind an "About this page" line under the title, closed until
  you open it.
- The Dashboard's setup banner goes through the four steps in order, and a Readiness check's
  Settings link opens Settings at the setting it is about. Delete the examples sits beside
  Keep the examples at the top of Get started.
- A guide refresh that leaves a few channels with no listings is noted on the account's
  Activity instead of raising an alert. Only a loss of at least 10% of the channels that had a
  guide (a setting) reaches Alerts.
- The Dashboard timeline marks every run of a job inside the 12 hours it shows, not only the
  next one. The "runs close to another job" dot on Scheduled Jobs leaves out the quick
  five-minute checks, so it marks jobs that could actually get in each other's way.

**Fixed**

- On the night the clocks fall back, a program in the second 1 AM hour is recorded in its own
  hour. The record and edit forms read every repeated time as the first one, so such a
  recording started an hour early or was cut an hour short. A time the clocks repeat or skip
  now gets a note saying which one it is, with a switch for a repeated one.
- Times entered in the hours after a clock change are no longer an hour off, and "Tomorrow" is
  labeled correctly on the days the clocks change.
- Saving an edit dialog that was opened before Auto-record moved the recording no longer puts
  the old times back. It says the recording moved and shows the new times.
- Alerts that outlived their cause now clear: storage alerts for folders no longer in use, and
  a failing-channel warning raised after the recording had already started. Lost-guide alerts
  can be dismissed like any other.
- When a sync cannot tell live channels from VOD, the sync log and the alert say why, and the
  sync finishes as Partial.
- When a channel that a group's TV Guide row was pinned to is deleted, the group goes back to
  automatic listings and says so, instead of keeping a pin that could later attach to an
  unrelated channel. A deleted account's id is never reused by a new account.
- The Maintenance page's backup list picks up the nightly backup, and one taken in another
  tab, without a reload.
- The Dashboard no longer slows down as more recordings are converting.
- The "Reachable from any device on this network" warning in Settings no longer shows a
  garbled copy of itself, and Readiness's notification check counts only enabled services.

## 0.35.0 - 2026-10-30

Tables that fit the window.

**Added**

- On Search Programs, when the window is too narrow for every column you have turned on, the
  rightmost columns are set aside so the Record button stays in view. The Columns button says
  how many are tucked away, and they come back when the window is wider. Your column setup is
  never changed.
- In a narrow desktop window, wide tables switch to the card layout phones use, so no table
  scrolls sideways. A channel group's member table does the same when it does not fit, with a
  note saying why.

**Changed**

- On a phone, the recording page's Segments table shows each segment as a card with every
  field labeled, instead of hiding five columns.

**Fixed**

- Bitrates on the channel group page, the new group dialog and the format plan read in
  megabits per second. They were labeled MB/s, megabytes, eight times the real figure.
- Buttons that carry a tooltip keep their bottom border instead of looking cut off.
- Searching programs with no filters says how many airings matched on how many channels. It
  used to call the airing count a channel count.

## 0.34.0 - 2026-10-29

Compare EPG schedules across your guide.

**Added**

- A channel group's page has a What's On card that lines up every EPG schedule the group's
  channels carry under the group's TV Guide row, and tints each program by how it differs.
  Show every channel or only the ones set to record, and every schedule, only the matching
  ones, or only the ones that differ.
- A new EPG Manager page scans every account's guide and finds the EPG ids that carry the
  same schedule: identical in every way, the same programs with some details differing
  (descriptions, subtitles, end times, or the New and Live title tags), or related. Each copy
  shows its program count, how far ahead it lists, and its details, so you can pick the best
  source and id for a channel. The scan runs in the background and can be started from the
  page or from Maintenance.

**Changed**

- Every icon in the app, the sidebar included, now comes from one consistent icon set, so the
  same action looks the same on every page.

## 0.33.0 - 2026-10-28

More choices when you click a program.

**Added**

- Clicking a program in the TV Guide opens a list of actions instead of going straight to the
  record dialog: schedule a recording, test the channel, preview it live, copy the stream URL,
  open the recording or play it while it records, find other airings, or go to the channel or
  group page.
- The channel page's What's on card opens the same list.

## 0.32.0 - 2026-10-27

Play your recordings in the browser.

**Added**

- Recordings can now be played in your browser. This is not intended to replace a proper
  media player, but it can be used to preview your recordings.
- Completed recordings also have an option to download the file.
- In progress recordings can be watched while it records. You can play anywhere from the
  beginning of the file up to ~10 seconds behind live.

**Fixed**

- Copy to clipboard works on pages served over plain http, where it silently did nothing
  before.

## 0.31.0 - 2026-10-27

Recording numbers that agree.

**Added**

- A recording's Stats card counts reconnects: the times the stream dropped and reopened
  inside a segment. The Recordings list no longer calls such a capture clean.
- A conversion counts the frames the decoder repaired by concealing damage, beside the
  frames it could not decode at all.
- Channel Search can list every channel whose guide is pinned to one EPG source.

**Changed**

- A recording's format is read again a few minutes in, so a feed that opened on a short
  stretch of a lower format no longer sets the format for the whole run. The activity log
  shows when it moves.
- The Recordings list reads a recording's format from the whole-file survey, so a row and its
  page agree on whether the file changed format.
- The capture-quality score's downtime line says it measures time with nothing being written,
  not content lost.

**Fixed**

- A scheduled recording no longer loses the last few seconds before its stop time.
- Downtime counts the whole of a segment that captured nothing, so it no longer reads less
  than the capture gaps inside it.
- A complete 59.94 fps recording no longer shows a fraction of a second missing for every ten
  minutes recorded.
- An EPG source refresh that was skipped, or cut short by a restart is logged instead of
  reading as a healthy import.
- Changing a channel's guide source while a refresh is running is refused with a message
  instead of racing the refresh.

## 0.30.0 - 2026-10-26

Get started, example channels, cleaner pages.

**Added**

- A Get started page that walks a new install through its four setup steps, with a dashboard
  banner and a menu link that go away once setup is done.
- Try it with example channels: one button adds free public channels to try ChannelBin before
  adding your own IPTV provider, then Keep the examples or Delete the examples when you decide.
- A recording that had trouble opens with a plain account of what happened: what went wrong,
  what ChannelBin did about it, and what file is left.
- Alerts that ChannelBin clears by itself stay on the Alerts page for a day under Cleared
  recently.
- Every event has a plain name on a recording's event log and on the channel and group
  Activity timelines.
- A quick start guide and a user guide, with new screenshots in them and in the README.

**Changed**

- A provider's divider rows, such as "##### NEWS #####", are hidden by default hide rules on
  new installs and on upgrade.
- The group ChannelBin makes by itself is now called "TV Guide health check", and every page
  that names it says what it does.
- Every page goes by the name its menu entry uses.
- Add Account defaults to Xtream.
- The record dialog says Record now for a show already on, and Channel Search's selection bar
  leads with Add selected to guide.
- The TV Guide and Channel Search mark a partial recording Partial instead of Recorded, and a
  recording stopped early with nothing else missing reads Stopped early.
- Menu badges and the footer show with the page, and each badge says what it counts.

**Fixed**

- A recording's page agrees with itself: restarts, downtime, capture gaps and joined segments
  add up, and the page follows a status change.
- A running recording's page says whether anything is being captured and keeps up through a
  restart, and a capture that came back no longer carries its old failure count.
- A stop ChannelBin made itself no longer shows as a red error exit.
- The channel page shows a test result as it lands, and the TV Guide and the menu's Recordings
  count follow a recording as it starts.
- A manual Stop no longer logs "Stop time reached".
- Hide Rules' match counts follow the channel list after a sync.
- The Readiness summary adds up, the database size includes its write-ahead log, and the
  footer and the dashboard show the same free space.
- Channel Search's info marker no longer draws as a blank box.

## 0.29.0 - 2026-10-22

Dead-stream retries come sooner.

**Added**

- A recording waiting on a dead stream raises an error alert, which clears by itself when the
  stream comes back or the recording ends.
- An advanced setting for the longest wait between dead-stream retries.

**Changed**

- Dead-stream retries wait at most 10 minutes between attempts by default, instead of stepping
  up to an hour.
- A retry that would come after the recording's window ends is no longer scheduled. The
  recording ends there and keeps what it captured.

**Fixed**

- Retry events name what actually went wrong, instead of quoting an unrelated line of ffmpeg
  output.
- A discarded placeholder segment no longer claims the stream dropped and reconnected.
- A failed or stopped recording that captured nothing shows its whole window as a capture gap.
- A failed recording's tooltip says what is actually on disk.

## 0.28.0 - 2026-10-21

Switch channel and Block accounts: a running group recording can now be steered from its own
page.

**Added**

- A group recording shows a chip for the channel it is recording from, beside the group's
  chip, on the recordings list, the dashboard and the recording's page. The recordings list
  can be searched by that channel's name.
- Switch channel moves a running group recording to another channel in the group. It lists
  every channel the group records from with why each one can or cannot be picked, and asks
  what to do with the channel it leaves.
- Block accounts on a running group recording's page blocks the account it is recording on
  and moves it off right away, saying before you save what the block will do to the
  recording.

**Fixed**

- The dashboard timeline shows how long each job usually takes instead of calling every
  runtime unknown.
- The timeline marks a sync or health check that will wait for a recording, including one
  booked to be capturing by the time the job is due.
- Health checks keep a run history, so the Jobs page can estimate how long one takes and a
  check moved out of a recording's way is pushed back by its own usual length.
- Run now on a job shows what the server said, including when the job is waiting rather than
  started.

## 0.27.1 - 2026-10-20

A maintenance release that closes the security advisories GitHub reported against the test
suite's dependencies.

**Fixed**

- Two packages used only by the test suite (undici and source-map-js) are updated to versions
  that close seven reported security advisories. Neither was ever loaded by the app or
  included in the container image.

## 0.27.0 - 2026-10-20

The Bug Buster release: over ninety backlog items closed, nearly all of them fixes.

**Changed**

- Cancelling a scheduled recording removes it, and both cancel buttons now do the same thing.
- "Finishing" is the word for everything a recording does after capture ends, and every
  bitrate says what it was measured from.
- A cancelled recording whose .ts was kept offers Retry conversion first.
- Buttons, status colors, switches and filter chips look and read the same on every page, and
  filter chips read as sentences.

**Fixed**

- Stopping a recording just as it starts a new segment no longer leaves a capture running in
  the background.
- Resuming a recording that had already finished no longer holds one of the account's
  connections until the app restarts.
- A recording moved off an account you blocked keeps a connection instead of being left
  without one.
- Retry conversion can no longer start a second post-processing run on a recording that is
  already being processed.
- Time lost while a group recording fails over to another member now counts as downtime, and
  a restart that captured nothing counts as one failure, not two.
- Setting the early-failure abort count to 0 turns the check off, as the setting says.
- When a provider moves to a new host, channels no longer drift back to the old one, a
  channel stuck on a dead host is repaired, and a group recording that restarts reconnects to
  the new host.
- A recording now takes its connection back from a preview on another account that shares
  the same login.
- A login whose password contains characters such as `?` no longer breaks every stream URL.
- A multi-segment recording can be joined when the output folder's path contains an
  apostrophe.
- Every page that warns about a nearly full disk uses the same threshold.
- Removing duplicate channels from a health check recalculates their health scores.
- A restart after a conversion has finished completes the recording instead of marking it
  failed.
- The Dashboard's joining and analyzing rows show their progress instead of a stale capture
  clock, and a recording waiting for a connection reads Waiting on the channel page too.
- A recording's format details describe the converted file, and a stream reporting a 90000/1
  timebase is no longer shown as 90000 fps.
- A failed move after recording has its own entry in the event log.

## 0.26.0 - 2026-10-20

**Added**

- When a feed's video stops but its audio keeps flowing, the recording says so, restarts the
  capture to get the picture back, and says when it returned. After a few restarts in half an
  hour, a group recording moves to another member and any other recording keeps the sound.
- Every list-page filter can exclude a value as well as pick it ("Status is not Failed"), on
  the recordings list, the Groups tab and a group's member list. Saved filters keep working.
- A sync names the provider categories that appeared or disappeared since the sync before it,
  with channel counts and a link into channel search for each one. The Accounts list's sync
  tooltip counts them.
- A recording's capture details say what each in-stream reconnect did to the file: the
  seconds the provider sent again, which the file holds twice, and any hole left in the
  timeline.
- The repository includes a simulated IPTV provider that the tests sync against and record
  from, with streams that stall, drop and lose their video on cue. Its recording tests run
  nightly in CI.

**Changed**

- Health check badges say Pass, Warn, Fail or Cancelled in the same colors everywhere, so a
  test that played badly shows amber instead of green. Recording badges use the Recordings
  list's labels and colors on every page.

**Fixed**

- A segment that connects while the video is out keeps its video track, so the finished file
  no longer puts that segment's sound in the video track.
- An account that went longer without a sync than the sync log is kept no longer reports 0
  channels removed on its next sync.

## 0.25.0 - 2026-10-15

**Added**

- A finished conversion is checked for missing video before its source .ts is deleted. If video
  is missing, the source is kept, the recording names each hole with its times, the Recordings
  list marks it "Gaps in file", an alert is raised, and Retry conversion converts it again from
  the kept source.
- A recording's event log names the app version that captured it and the version that converted
  it.

**Changed**

- Switching a conversion from the GPU to the CPU after a GPU failure no longer uses up one of its
  restart attempts.

**Fixed**

- A conversion that dies and resumes no longer leaves holes in the video when the dead attempt's
  audio had run past its video.
- A conversion holds the last picture across every gap in the video: a long video-only gap no
  longer closes up and puts the rest of the video ahead of its sound, and video that ends before
  the audio is padded out.
- A GPU conversion that dies is diagnosed from all of its error output, so a GPU failure is no
  longer mistaken for a damaged recording, and an audio fault during a GPU encode is no longer
  blamed on the GPU.
- Missing video is measured over the whole file, and the detail page's Video row says how long
  each format held instead of calling a whole segment the format its opening seconds had.
- Saving a new search to an auto-record rule asks what to do with the scheduled recordings the
  new search no longer matches, instead of keeping them scheduled and counting toward the rule's
  cap.
- A support bundle's log tail reads across rotated log files.

## 0.24.0 - 2026-10-14

**Added**

- Auto-record rules: save a Programs search as a rule, and every new matching showing is
  scheduled as an ordinary recording, checked whenever the guide changes and once an hour. Each
  rule has its own page showing what is coming up, what it decided and why, with edit, pause,
  check now and delete.
- When the guide moves a program that an auto-record rule scheduled, that rule's recording moves
  with it instead of the program being scheduled a second time. Recordings you scheduled
  yourself are never moved.
- Search Programs filters by day of week and by time of day, and a rule can use both.
- Re-encodes can use HEVC on the GPU, with GPU decoding, a maximum resolution, an audio channel
  layout and optional loudness leveling.

**Changed**

- A re-encode produces one consistent format for the whole recording, at the largest picture and
  frame rate it captured, and stays on the GPU when a recording changed format partway through.
  The default damaged mode also re-encodes a recording that is not one consistent format.
- A channel group shows its duplicates as one line with Show and Remove duplicates, and each
  extra copy carries a badge naming the copy it duplicates.
- An account's Hosts and Logins cards always show the host its streams are on and its own login.

**Fixed**

- Removing a duplicate from a group carries its guide listing and schedules over to the copy
  that stays, instead of skipping copies from another account.
- Checkboxes in dialog lists stay their normal size instead of stretching across the row.
- On Search Programs, typing into Program length, date and time boxes no longer loses the caret
  or scrambles digits, facet counts match the list under One row per channel, and the + Filter
  popover can set a typed value.

## 0.23.0 - 2026-10-02

**Added (experimental)**

These account features are complete and shipped, but new and lightly tested outside one
install, so expect rough edges and please report what you hit. An account that uses none of
them behaves exactly as before.

- An account can list the other host names its reseller hands out. When a recording, health
  check or preview fails because the active host stopped resolving, the account moves to the
  next one that does, with an alert and an event on the recording.
- An account can list its other logins, each with its own seat count. A capture takes a seat
  on the first login with one free, and a login the server refuses is skipped while another
  has room.
- Put accounts that reach the same backend on a provider, and let two of them share a login,
  so its seats count once and a block on either account covers both.
- Channels on one provider with the same stream id are recognized as one channel: channel
  search folds them into one row, and a channel group says what a second copy covers as a
  backup.

**Changed**

- When duplicate channels are folded, a copy still in the provider's feed is kept ahead of one
  that has gone missing.

**Fixed**

- Add to channel group on the channel page shows the server's warnings and lets you go ahead,
  instead of closing as if the channel had been added.

## 0.22.0 - 2026-09-29

**Added**

- Save the Recordings list's filters under a name, load one again with a click, and make one
  the default so the list opens already filtered.
- Schedule several showings at once from Search Programs: tick them, pick one recording
  profile, and review what will be created before it is.
- Capture screenshot on the channel page saves one live frame without running a health check.
- Recording profiles get the same filename designer as Settings, with their own tag cleanup
  lists, and the record modal renames a showing when a different profile is picked.
- Run now on five housekeeping jobs on the Jobs page.
- The Home Assistant status API names the account each recording in progress is on.

**Changed**

- The Jobs page keeps itself current: countdowns move and jobs that fire update their rows
  without a reload.
- The Groups list and the channel page follow a health check as it runs, instead of showing
  results as they stood when the page was opened.
- Every confirmation is the app's own dialog, with the button named for what it does, instead
  of the browser's.

**Fixed**

- Recordings with AC-3 or E-AC-3 audio, 5.1 included, convert through the audio-copy fallback
  instead of failing it, and copied 5.1 AAC is no longer damaged.
- A recording's pre-check, retry and resume jobs show on that recording's row on the Jobs page,
  instead of as raw ids with a Skip that did not work.
- Deleting an account removes its channels' health check screenshots.

## 0.21.0 - 2026-09-27

**Added**

- Block one or more accounts for a stretch of time, so a TV can watch live on an account
  ChannelBin also records from. While a block holds, no recording, failover, health check or
  preview opens a stream on it. Set it from the record modal for that recording's time, or from
  the account pages for up to 24 hours. A recording already running on a newly blocked account
  moves to another group member, and skipping a blocked account never counts against a
  channel's health.
- Delete a single health check from a channel's Test History. The channel's health score is
  worked out again from what remains, the confirm shows the score it will land on, and the
  Activity Timeline records the delete.
- The Home Assistant status API lists each provider account and each recording being captured,
  so the integration can show a device per account.

**Changed**

- Test History marks the tests that a reset or step back took out of the health score.

**Fixed**

- A recording whose video changes resolution or frame rate part-way through says so on its Stats
  card, in its event log and on the Recordings list, instead of looking like a clean capture.
- The account page follows a sync as it runs, counts down to the next one, and stops offering
  Sync now once a sync has started, all without a reload.
- A sync in progress shows as running in the account's sync history and Activity, instead of a
  grey "IN_PROGRESS".

## 0.20.0 - 2026-09-26

**Added**

- Sync now asks before it runs, and can stand in for the account's next scheduled sync so the
  two do not run back to back. A setting chooses whether that switch starts on.

**Changed**

- A scheduled recording that cannot start yet says what it is waiting for, a free connection on
  its account or an mp4 conversion to finish, and how late it is.

**Fixed**

- The Dashboard shows a recording starting and ending without a reload.
- The Recordings list follows recordings as they start and finish, and its "in 5 min" times
  count down.
- The Alerts page shows new alerts, and alerts that clear on their own, without a reload.
- A channel listed in a guide file under two ids that differ only in case no longer shows every
  program twice.
- A recording's event log shows a failed or cancelled join or conversion as a failure instead of
  a success.
- Deleting a recording, health check or missing channel can no longer cause a later health check
  to be left out of a channel's health score.
- A channel hidden while it was in a health check is hidden once Remove Duplicate Channels takes
  it out of that check.

## 0.19.0 - 2026-09-25

**Added**

- Conversion can re-encode video on an Intel Quick Sync or AMD GPU through VAAPI instead of
  the CPU. It is off by default and has its own quality setting.
- If the GPU is turned on but does not work, the conversion finishes on the CPU and says so on
  the recording, in an alert and on Maintenance > Readiness.
- Turning GPU encoding on tests the GPU right away and shows the result when you save. The test
  also runs at startup while the setting is on, and every conversion's GPU check updates
  Readiness.
- The container image includes the Intel GPU driver and gives the app access to a passed-in
  /dev/dri device on its own.
- The README, the example compose file and the Unraid template show how to pass the GPU to the
  container.

## 0.18.1 - 2026-09-24

Fixes a test that could fail at random: its child process could miss a shutdown signal that
arrived just before it went to sleep, and was then killed instead of exiting cleanly. That
failure is what kept 0.18.0 from being published, and nothing in the app has changed between
the two, so this is the release to install for everything listed under 0.18.0 below.

## 0.18.0 - 2026-09-24

**Added**

- A channel group's TV Guide row fills any time its lead member's listings do not cover from
  the group's other members, so one member with a single day of guide data no longer cuts the
  whole row short.
- A group can choose whose listings lead its TV Guide row, without changing which member it
  records from.
- A group can set a default recording profile, pre-selected when recording from the group's TV
  Guide row or search result.

## 0.17.0 - 2026-09-24

**Added**

- An account can take its guide from more than one source: a separate XMLTV URL, or a guide
  another account already downloads.
- Guide sources have a priority order, and a channel can be pinned to one source.
- A channel's guide id can be set manually.
- EPG sources can match by name instead of just EPG ID.
- Compare your EPG sources and see how they differ.

**Fixed**

- A sync deferred behind another account's sync moves its own schedule forward instead of
  colliding again every interval.
- A recurring health check saved with no time is refused with an alert instead of running every
  second.
- The scheduler keeps running through a locked database write, and raises an alert if it ever
  stops.

## 0.16.2 - 2026-09-22

Fixes a test that could fail at random: it searched a whole rendered page for a
two-character string, which the page's own security token could contain by chance. That
failure is what kept 0.16.1 from being published, and 0.16.1 in turn was what 0.16.0
needed. Nothing in the app has changed across the three, so this is the release to
install for everything listed under 0.16.0 below.

## 0.16.1 - 2026-09-22

Fixes a test that could fail on a loaded machine for reasons unrelated to what it was
testing. That failure is what kept 0.16.0 from being published, so nothing in the app
itself changed between the two: this is the release to install for everything listed
under 0.16.0 below.

## 0.16.0 - 2026-09-22

**Changed**

- The Home Assistant integration now lives in its own repository,
  [channelbin-homeassistant](https://github.com/TheForgetfulDev/channelbin-homeassistant), and is
  installed from there.
- One width now decides the phone layout, 960px. A desktop window or a tablet narrower than that
  gets the phone arrangement where it used to get a mix of the two.

**Fixed**

- A phone held in landscape mode gets the phone layout. The app switched its shell and its
  components at two different widths, and a landscape phone landed between them, so wide tables
  reflowed for neither.
- README fixes for the Home Assistant integration.

## 0.15.0 - 2026-09-22

**Added**

- Search Programs (EPG) says how many channels its matching airings are on, not just how many
  airings there are.

**Changed**

- A channel group can no longer have duplicate health checks. Clone is one screen with a switch
  for copying the schedule and profile, the Pick best format modal is gone, and "this group
  records" now means at least one member has Recording turned on.
- A group's health check shows one "Test now" button in every state except for running.

**Fixed**

- The schedule picker for a group's health check opens on the maintenance window instead of a
  specific time.
- The Dashboard's accounts and health sections keep themselves current on a page left open.
- The Search index card on Maintenance notices a rebuild that starts after the page loads, which
  is how every account sync ends.
- The TV Guide's recording chip stops saying Recorded while a recording's segments are still
  being joined and checked.
- The Dashboard timeline legend, four Settings fields and an account's activity line say a
  clashing job is deferred, which is what happens to it, rather than skipped.
- The group Settings modal no longer prints "undefined" under its Format explanation or leaves
  the recording setup button floating mid-panel.

## 0.14.0 - 2026-09-21

**Added**

- A running health check says how much longer it has left, on the group page and on the
  Dashboard.
- Channel search can filter on whether a health check watches a channel, so you can find the
  holes in your monitoring.
- Each account on the Dashboard shows its health signal: average score, how many of its
  channels are failing now, and a band bar.
- Account is a real column on a channel group's member table, carrying the provider's name and
  not just a colored dot, sortable and reorderable like every other column.

**Changed**

- The automatic TV Guide Channels health check can be unscheduled, like every other check.
  Where the app used to advertise that check's incidental coverage of a group, it now says No
  coverage rather than naming a schedule that will never fire.
- The Drops column on a group's member table is off by default.

**Fixed**

- The Dashboard's live timeline advances with the clock instead of freezing at the time the
  page was loaded.
- An account with auto-sync turned off says off under Next sync, instead of a bare dash.

## 0.13.0 - 2026-09-20

**Added**

- A finished recording can write an .nfo file and a poster image next to the video, so Plex,
  Jellyfin, Emby and Kodi show its real title, synopsis, air date, genre and rating instead of
  guessing from the filename. Off by default, with a per-profile override.
- Recordings keep their own copy of the program's synopsis, genre and rating, shown in a
  Program card on the recording page, so the details survive the guide data being pruned.
- An Edit details button on that card lets you correct the title, synopsis, genre and rating
  before they reach the sidecar, lock them against being refreshed, and turn the sidecar off
  for one recording.
- A recording profile can carry its own poster image, uploaded in the profile's edit modal and
  used as the artwork for every recording made under it.
- The poster frame for a finished recording is taken from inside the program itself, 60 seconds
  past its real start by default, so front padding cannot put a countdown clock or the previous
  show on the cover.
- The TV Guide's record modal opens with a full program header: title, subtitle, when it airs
  and how long, the channel, the whole description and matched tags. Tapping a program on a
  phone goes straight there.
- Channel search has a rows-per-page menu of 100, 250 or 500, and a setting for the size it
  opens with.
- The raw config.yaml editor in Settings has a Validate button, and Save refuses text it can
  see is broken instead of taking every page down.
- The unmonitored-members warning on a channel group can be hidden per group, like the group's
  other warnings.
- The channel detail page links the account that owns the channel.

**Changed**

- The Home Assistant integration declares the oldest ChannelBin it runs against. Against an
  older server its sensors go unavailable and Home Assistant shows a repair issue naming both
  versions.
- The Readiness alerts check counts unread errors only, matching the Alerts page, and is
  advisory: it no longer turns the headline red or puts a badge on the Maintenance menu.

**Fixed**

- Deleting a recording removes everything it wrote, including a kept .ts source and
  ChannelBin's own thumbnail.
- The recording page shows the running segment's real size and rate while it captures, instead
  of 0 B.
- A cancelled recording's page says what the cancel actually left on disk, instead of reporting
  the capture as discarded while offering to convert it.
- The Dashboard stops counting down a conversion that is paused behind a live recording, and
  says what it is waiting on.
- The logo cache job is only scheduled when the feature is on, instead of ticking every five
  minutes to do nothing.
- Pre-migration database snapshots are written next to the database they back up.
- A channel group's Updated date moves when you add or remove channels, change a member's
  switches, or edit its health check.
- The group page's Add Matching Channels list marks channels the provider has stopped sending,
  the same way every other list does.
- The Maintenance menu's readiness counts are red and amber instead of grey.
- The desktop sidebar is wide enough for its own menu labels.

## 0.12.0 - 2026-09-18

**Added**

- The Accounts list compares your accounts side by side: a line of live numbers under each
  account, and a comparison over 7, 30 or 90 days or all time with a sortable table, share
  charts and trend charts.
- Each account's page has a Usage section with recorded time, recordings, stalls, failovers and
  health checks over a chosen window.

**Changed**

- Editing the times of a scheduled group recording picks the member that should serve the new
  window, and switches to one on an account with a free connection instead of warning about a
  clash it could avoid.
- Restart no longer refuses over a recording whose conversion is waiting on another recording.
  It names those recordings and what a restart costs them.
- Inside a container, the Restart confirm warns that the container needs a restart policy to
  come back up.

**Fixed**

- Account usernames and passwords no longer appear in the Readiness login check, or in sync
  errors, alerts and the log when a provider host cannot be reached.
- Recorded time under failover is credited to the account that captured each part, not all to
  the account the recording ended on.
- The Restart dialog notices the app is back after a fast container restart instead of waiting
  forever.
- Dashboard badges follow each recording's real status: a finished capture stops showing
  Recording, a cancelled one stops showing live, and Waiting now appears.
- A "waiting for a connection slot" alert clears when that recording fails to start.
- URLs with a trailing slash open the page instead of a 404.
- The Readiness check that the database accepts writes catches a read-only database, and the
  sync line reports the oldest sync's age as its label says.
- A few pages and API calls answer with a clear error instead of a server error when given
  malformed input.

## 0.11.0 - 2026-09-18

**Added**

- A preview button that allows you to play a live stream of any channel so you can verify it
  works and that it is what your EPG says it is. Note that channel health checks are still the
  ideal (and automated) way to verify a channel functions, but the preview option lets you
  actually watch it. Also note this is NOT designed as an actual IPTV viewing application, it's
  just to preview a channel.
- The app regularly checks every folder it is set to write to and alerts you if any fail.
- The support bundle includes the Readiness report.
- The Home Assistant integration can be installed through HACS as a custom repository.

**Changed**

- All images (recording thumbnails, health check screenshots, and cached channel logos) now share
  one images folder. Each one is stored in their own subfolder, but it makes managing that
  directory much easier.

**Fixed**

- The thumbnail folder can be changed in Settings. Before, an install that could not write to the
  default folder had no way to stop thumbnails failing.
- Channel health scores give each health check its full weight again. A default check had been
  counting as half an observation since checks were shortened to 30 seconds. Existing scores are
  unchanged.
- Rebuilt some tables that required horizontal scrolling when viewing from a phone.

## 0.10.0 - 2026-09-17

**Added**

- Settings opens in a Basic view with the settings a new user is most likely to need (or want) to
  change, and a Basic/Advanced switch. Search still finds every setting from either view.
- Every setting changed from its default is marked, and a filter shows only those.
- A setting that has no effect while a switch or mode is off fades and names what it depends on.
  Settings that can be overridden by a profile, channel, or account have an indicator and a link
  to where that override can be set.
- Recordings can read a stream at real-time speed, as a default or per channel, and switch to it
  on their own when a provider replays its buffer after a reconnect.
- A published container image at `ghcr.io/theforgetfuldev/channelbin`, which the example compose
  file now uses, and an Unraid Community Apps template.

**Changed**

- The capture read timeout now defaults to 20 seconds instead of 5, so a stream is no longer
  dropped during the normal wait between a provider's chunks. An install that set its own value
  keeps it.
- Settings fills the page width, and the larger cards group their fields by what they control.

**Fixed**

- Ctrl/Cmd-click and middle-click on list rows, dashboard tiles and program titles open a new tab
  instead of replacing the page.
- Several "Default:" lines on the Settings page showed the wrong value, and some descriptions no
  longer matched what the app does. Both now match the app.

## 0.9.3 - 2026-09-16

**Fixed**

- Cancelling a recording while it was starting could leave its capture running with nothing able
  to stop it, and after a restart a recording could be started twice, with two captures writing
  the same file. A start now claims the recording before doing anything, so either one owner
  starts it or the cancel wins.
- A recording that was still retrying a dead stream when its time ended was decided by whichever
  of two jobs ran first, and one of them failed the recording without saving what had already
  been captured. Anything captured is now always joined into a file; a recording fails as a dead
  stream only when nothing was captured at all.
- A crash, restart or out-of-memory kill during a segment join left the join's ffmpeg running
  and writing the output file while the next start began a second join beside it. The join is
  now tracked like every other capture, stopped at shutdown, and its partial file removed.
- A crash at the very end of a resumable conversion could leave it believing its work was still
  to do, and the next attempt then deleted the finished file and failed the recording. The
  finished file is now recorded before anything is cleaned up, and a complete, readable file
  already in place is kept rather than destroyed.
- Most failed recordings said "the stream could not be reached" whatever actually went wrong.
  Every way a recording can fail now records its real cause, the recording page says it, and it
  offers only the recovery actions that can work - a join that would refuse the same clips again
  is no longer offered.
- A stream restart that could not launch ffmpeg was counted twice, so a recording could give up on
  its stream sooner than it should have. A recording that has already failed is also no longer
  failed a second time, which had counted the failure against its channel's health score twice.
- A recording with no channel - recorded from a URL, or whose channel was later deleted - never
  recorded that its post-capture analysis had finished, so every restart read the whole file
  again and reported an earlier check as unfinished.
- Recomputing a channel's health score could arrive at a different number from the one stored,
  because a recording's observations were replayed in the wrong order. Each observation now keeps
  the moment it was applied, and a replay reproduces the stored score.

## 0.9.2 - 2026-09-15

Published as a container image only; these changes first reach this repository with 0.9.3.

**Fixed**

- The Logs page works in the Docker image, where it had two separate problems. One file shipped
  without read permission for the unprivileged user the container runs as, so the page loaded
  but its script did not, and it sat on "Loading history..." forever. And containers logged only
  to standard output, so even with the script loaded there was no log file to show. The image
  now normalizes file permissions as it is built, so no file can arrive unreadable again, and
  containers write a log file as well, leaving `docker logs` unchanged. An existing container is
  updated automatically on its first start after upgrading - nothing to edit by hand.
- A Logs page with no log file configured now says so and names the setting, instead of showing
  an empty page with no explanation.

**Changed**

- The support bundle now records how the install is deployed - whether it is running in a
  container, and as which user. A permission error means completely different things on a normal
  install and in a container, and nothing in the bundle previously said which one it came from.

## 0.9.1 - 2026-09-15

**Changed**

- Internal only, with no change to how the app behaves. Code that had been duplicated without
  being reused correctly was cleaned up, and code comments that had not been updated as the
  code changed were brought current.

## 0.9.0 - 2026-09-14

**Added**

- A feed that freezes or loops is now caught while the recording is still running. ChannelBin
  watches how much video is arriving against how much time is passing, and stops a capture that
  has been running faster than real time, rather than letting it fill hours with one repeated
  lap of the same content.
- The two phases that used to look hung now report progress. Joining a recording's segments
  shows percent, how many segments have been joined, elapsed time and an estimate; the
  post-capture analysis names which pass is reading and how far through the file it has got.
  Both appear on the recording, in the recordings list and on the Dashboard.
- A finished segment that delivered more video than the time it ran for is named in plain
  language on the recording's timeline and flagged on the recording itself. Nothing is thrown
  away - it is there to be judged before you sit down to watch.

**Fixed**

- Some providers answer a dead channel with a finite black "channel offline" clip instead of
  dropping the connection. ChannelBin recorded it: the clip drained in seconds, looked like an
  ordinary restart, and was fetched and joined again and again, putting hours of black in the
  middle of a recording. Such a segment is now recognized, kept out of the join and out of every
  coverage figure, reported loudly on the recording, and counted against the channel that served
  it. A health check spots the same thing.
- A provider that stopped sending bytes while holding the connection open cost a killed capture,
  a fresh connection and a new segment. The capture now times the dead socket out and reconnects
  inside the same segment, and reports how many times it had to.
- A health check that failed while probing a provider's offline placeholder was defining that
  channel's format, which filtered the channel out of every recording in its group. Only a
  completed check now sets a channel's format, and a group member row that shows one check's
  numbers while judging on another says which check it used.
- Damage detection weighted each segment by how long it took to arrive rather than by how much
  video it holds, so recordings that arrived faster than real time were reported damaged and
  sent into full re-encodes.
- The same recording could read "Joining" on one page and "Concatenating" on another. Every
  surface now uses one name per status.
- A second app start-up deleted the capture log of a recording that was already running, so the
  reason a segment ended could be lost with nothing saying so. Only the process that owns
  startup recovery sweeps those logs now, and a lost log is reported on the recording instead of
  looking like silence.

## 0.8.0 - 2026-09-14

**Added**

- Readiness check. It verifies your install to make sure everything is healthy and properly
  set up.
- A conversion that is waiting on an active recording moves to a paused state instead of
  acting like it's doing something.
- A scheduled sync that a recording blocked is caught up at the first free moment instead of
  waiting a whole interval, and an account that falls a full interval behind raises an alert
  that clears itself.
- The Activity chip lists each running task as its own clickable row, and the chip itself
  opens the tooltip rather than navigating away.

**Changed**

- The netted "Content missing" figure is replaced by two independently measured ones: wall
  clock when nothing was capturing, and how the finished file compares against the time the
  capture actually ran.

**Fixed**

- A conversion that had to step aside for a recording was killed and restarted from the
  beginning, losing hours of encoding. It is now suspended in place and continues where it
  left off.
- A conversion killed by a stall, a crash or a restart re-encoded the whole file from the
  start. It now resumes from the last completed part.
- Joining a recording's segments was killed by a fixed timeout even while it was writing at
  full speed. It is now supervised on progress, and a failed join no longer leaves a partial
  file behind.
- Restarting the app with a recording mid-analysis re-ran the whole analysis and counted it
  into the channel's health score a second time.
- The check that decides when a conversion yields to a recording used the recording's whole
  length rather than the work left, and did not count a recording's own post-capture work as
  a conflict.

## 0.7.1 - 2026-09-12

**Fixed**

- An alert for a failed conversion or file move could stand forever under Active alerts, where
  no Dismiss is offered, even after the recording had converted or moved successfully. Those
  alerts are now re-examined when the app starts and taken down once it can see the work
  completed, with a log line naming what it saw.
- The alert banner above every page now says when the alert was raised, so an alert from last
  week no longer reads exactly like one that just happened. The full date and the age are on
  hover and in the details view.

## 0.7.0 - 2026-09-12

**Added**

- The Alerts page splits into two cards. Active alerts holds the ones the app takes down by
  itself once the condition clears, and offers no Dismiss anywhere, so a problem that is still
  true cannot be waved away and forgotten. Past alerts holds everything else.
- The alert counter in the menu shows errors and warnings as separate counts rather than one
  total, and informational notes are no longer counted at all. The banner shows the most severe
  unread alert instead of the newest, with one-click Mark read, and its details view moves
  "Ignore future alerts like this" one level down.
- The account page shows how many entries each sync skipped: stream URLs with no scheme, and
  stream ids repeated within one feed. The counts appear on the last finished sync, on each
  line of the sync history, and in the accounts list tooltip.
- The accounts list refreshes itself while a sync is running, instead of showing SYNCING and
  stale counts until the page is reloaded by hand.
- The Hide Rules page says when a rule pass was refused because other work was running, and a
  skipped account sync is recorded in that account's own sync history.

**Changed**

- Twelve kinds of alerts are no longer raised. Each reported a fact that is not a problem, and
  each is now shown on the group, recording, account or page it concerns. Existing alerts of
  those kinds are cleared on upgrade.
- A group format warning appears only when the format was pinned by hand and a member with
  Recording on measures something else. Previously every group whose members spanned formats
  wore a red badge and a banner, counted members that were not recording, and claimed that
  mixed formats break failover, which they do not.
- A group's automatic format is settled once at the end of a health check run, over complete
  data, rather than re-decided after every single channel test over a half-updated picture.

**Fixed**

- Deleting a recording left its alerts attached to the row number, which was then reissued to
  the next recording created, so those alerts silently re-attached to an unrelated recording
  and deep-linked to it. A recording's number is now retired when it is deleted, and the
  alerts are unlinked on the way out.
- Failed syncs, file moves, concatenations and conversions reached the Alerts page only as
  untyped application errors that nothing could ever clear, and doubled up with the typed alert
  for the same event. Each now has its own kind and clears when the failure recovers.
- The alerts for a recording waiting on a connection slot and for a channel group in the TV
  Guide with no recording member stayed up after the condition had cleared. Both now take
  themselves down, and the guide-row alert links to the group it names.
- The database snapshot taken before a schema migration was an empty file rather than a copy of
  the database being migrated.
- Tooltips printed a literal character code in the middle of a sentence instead of breaking the
  line.

## 0.6.0 - 2026-09-11

**Added**

- Maintenance has an External tools card showing which ffmpeg and ffprobe the app is actually
  using, their versions and where each was found, plus the ffmpeg components ChannelBin relies
  on and whether this build has them. A standing alert is raised when either tool cannot be
  run.
- ffprobe has its own path setting beside ffmpeg's. Left blank, it follows a configured ffmpeg
  to the ffprobe beside it, so pointing the app at a separate ffmpeg build moves both tools
  together. Both paths expand a leading `~`.

**Changed**

- ChannelBin no longer bundles an ffmpeg through pip: `ffmpeg` and `ffprobe` must both be
  installed. The app targets the ffmpeg 7.1 series, and the Docker image fails to build rather
  than ship a different one.

**Fixed**

- The Docker image could not start in any earlier release: a config write failed with a
  permission error before the app served a request.
- With ffmpeg present but ffprobe missing, channel tests and recordings reported the empty
  result as a fault in the stream. They now say the tool is missing.
- 4K channels that are not HDR were tonemapped as if they were, darkening their screenshots by
  about a third, and HDR sources that labeled only part of their color information fell back to
  an untonemapped screenshot.

## 0.5.1 - 2026-09-10

**Added**

- Scheduling a recording against a channel group now says which member it would use. The
  record modal names that member and its account, and says the choice can change before the
  recording starts and again while it is running, so a group no longer looks identical to a
  single channel while meaning something different.

**Fixed**

- The record modal's footer overflowed the panel on a phone, putting Cancel and Schedule
  recording out of reach.
- The Search Programs (EPG) landing page had slowed as channel group membership grew, because
  it ranked group members over every showing on screen even when the page held none of them.
- The test suite failed instead of skipping on a machine with no ffmpeg installed.

## 0.5.0 - 2026-09-09

**Added**

- A channel's health score can be rolled back by hand from the Channel Health card: a full
  reset that returns it to no score at all, and a repeatable step back that unwinds the single
  most recent thing that moved it. Nothing is deleted to unwind a score - the observation
  behind it is excluded instead, and stays on the channel's timeline marked as not counted, so
  a recording is never destroyed to correct a number.
- A channel group's members can be filtered by EPG id, and the member table can show it as a
  column. The EPG-mismatch banner's Review members button now lands on the members it is
  warning about, rather than on the recording-enabled set.

**Changed**

- Dashboard now leads the main menu, above any section heading. The Channels section is
  retired and its two entries moved into Library, as Channel Search and Channel Groups.

**Fixed**

- HEVC channels always screenshotted as a blank gray frame, which left every one of them
  carrying an unearned "screenshot appears solid color" warning and a health score depressed
  by it - and, since health score is how a group ranks its members, permanently demoted in
  group selection. Screenshots and live recording thumbnails now decode from a keyframe.
- A channel test's frames-received percentage measured the expected frame count against the
  container duration rather than the video stream's decode span, so a complete capture read as
  incomplete and the shorter the test the worse it looked. Healthy high-frame-rate channels
  were losing health score for frames that were never missing.

## 0.4.1 - 2026-09-09

**Added**

- Recordings from a channel group now move to another member when the one they are on keeps
  stalling, even when every restart succeeds. Previously only a feed that stopped answering
  triggered failover, so a feed that stalled constantly and always came back never did. The
  trigger is a rate (by default 3 stalls within 30 minutes, configurable globally and per
  recording profile), and the member being left is demoted rather than dropped, so it stays
  selectable if nothing better is available.

**Fixed**

- Deleting a recording whose conversion had failed left the partial output file and the
  conversion scratch files on disk, with nothing in the app pointing at them. For a long
  recording that could be several gigabytes. Both are now removed with the rest of the
  recording.
- A channel group's format lock could be won by a format that none of the members the group
  actually records from had, because the ranking counted every member rather than the
  recording-enabled ones.
- The format strategy picker previewed a different set of health check results than the
  engine ranked on, so its preview could disagree with the lock that was applied.
- The "Healthiest member's format" option was labeled with the group's existing lock instead
  of that member's measured format, and a bucket whose channels were all in warning was
  described as healthy.
- A bucket that cannot be ranked now dims, as the rest of the list already did.

## 0.4.0 - 2026-09-08

Initial public release.

Everything below already existed before this tag - the app was developed privately and this
is the first version anyone else can install. There is no earlier public release to compare
against, so this section describes what you get rather than what changed.

**Recording**

- Scheduled recordings by channel, group, or raw stream URL, one time or recurring.
- Stall detection with automatic ffmpeg restart, then concatenation of every segment into a
  single output file. Stall timeout, restart delay, and failure ceiling are all configurable.
- Fast-fail handling for a stream that never really starts, and failover to the next-highest
  scored member of a group when the active feed dies mid-recording.
- Post-processing to mp4 or mkv, with re-encode triggered only when the capture is measurably
  damaged (or always, or never).
- Filename templates with a live preview, an optional move to a finished directory, an
  optional post-recording script, named recording profiles, and an optional retention sweep.

**Visibility into what happened**

- A live dashboard with elapsed and remaining time, bytes captured, stall and failure counts,
  and a periodically refreshed thumbnail of the frame being recorded right now.
- A per-recording event log covering every stall, restart, failover, and conversion step, with
  timestamps and reasons, plus a per-segment size and duration breakdown.
- Capture diagnostics stored alongside the recording, so a failed capture can say why.
- Alerts, with optional push delivery through Apprise service URLs, rate limited.

**Channels, guide, and search**

- Xtream and M3U/XMLTV accounts synced on a schedule, with sync logs, per-account connection
  limits, and a sync that stands aside while a recording is running or about to start.
- A scrollable multi-day TV Guide built from the imported EPG, with indicators on programs
  that already have a recording scheduled.
- Channel search and airing search across the whole catalog, with filters, facets, and saved
  columns, built to stay responsive on catalogs well past a hundred thousand channels.
- An EPG browser, channel tags, and groups that collapse duplicate feeds of one logical
  channel into a single guide entry ranked by health score.
- Health checks that connect to a channel, measure resolution and bitrate against configurable
  thresholds, capture screenshots, and feed a rolling per-channel health score.

**Operations**

- Docker image and bare-metal install, both driven by one `config.yaml`.
- Automatic startup migration of the config file and the database on upgrade.
- Automatic config and database backups, a log viewer, an in-app settings editor, a jobs page,
  a maintenance page, and a sanitized support bundle for sharing diagnostics without sharing
  credentials.
- Optional password gate for the whole app, and a read-only Home Assistant integration.
