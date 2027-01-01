# The player API

ChannelBin TV is a work in progress and has not been released yet. It is in testing and will be available soon.

What a ChannelBin TV app talks to. An IPTV player like TiviMate knows ChannelBin only as an Xtream login: it can ask for a list and a stream, and ChannelBin can answer or hang up. An app written for this API is told why a play stopped or moved, can move a play off a channel from the remote, hears about a changed channel list at once, and tells ChannelBin what it is actually drawing.

It is off by default. Turn it on from the TVs card on the IPTV Output page ("Let ChannelBin TV apps connect"). It answers only while the IPTV output is on too. While it is off every route answers 404. A TV in another house reaches it through the public port, once that is switched on for it: see "From outside the home network" below.

Everything is under `/api/player/v1/`. Answers are bare JSON objects; a failure is an HTTP status with `{"error": "a sentence"}`. Times are UTC, like `2026-12-24T13:00:00Z`. `/v1` only ever gains things: ignore keys you do not know.

## A TV is a device, and a device belongs to a login

Each TV is paired once and holds a token. It belongs to one IPTV output login, and gets that login's channels, accounts, stream limit and arrangement. Several TVs can share a login. Turning the login off, or removing the TV on the IPTV Output page, refuses the TV from then on.

Send the token on every request but the three open ones:

```
Authorization: Bearer <token>
X-App-Version: 0.1.0
```

No token, a wrong token and a login turned off all answer the same `401 {"error": "Invalid or missing device token"}`: an app that gets a 401 should stop asking and offer to pair again. Ten wrong tokens or IPTV output logins from one address lock that address out of the player API and the IPTV output for a while. A locked-out address answers `429` with a sentence to show, right token or not: the TV is still paired, so keep the token and try again later. The three open routes answer even then.

## Pairing

| Request | Answer |
|---|---|
| `GET /hello` (open) | `{"name": "ChannelBin", "api": 1, "capabilities": [...], "paired": false}`. With a valid token: `paired: true`, `version`, `instance`, `device: {id, name}` and `may: {"record", "recordings"}`, what its login lets a TV do with recordings |
| `POST /hello`, body `{"decoders": {"video": ["h264", "hevc"], "audio": ["aac", "ac3"]}}` | The same answer, and ChannelBin keeps what this TV can decode (ffprobe's codec names). Send it at every start. A recording is judged against it when the TV asks to play one; a TV that never said is judged as a browser is |
| `POST /pair` (open), body `{"app_version": "0.1.0"}` | `{"code": "K7QM2X", "poll": "<secret>", "expires_in": 600, "pair_path": "/iptv-output?pair=K7QM2X"}` |
| `POST /pair/poll` (open), body `{"code", "poll"}` | `{"status": "waiting"}`, or once a person has typed the code `{"status": "paired", "token": "...", "device": {id, name}}`. `404` when the code ran out or was already collected |

`POST /pair` also answers `outside`: `true` when the request came in on the public port. There `pair_path` is `""`, because the page that takes the code is not on that port: show the code with no QR code and say to read it out to whoever runs ChannelBin.

The TV shows the code, and a QR code for the server's address plus `pair_path`. A person opens the IPTV Output page, chooses Add a TV, types the code, names the TV and picks its login. The TV polls every two seconds or so and is handed its token once; keep it. A code lasts ten minutes and works once.

## The channel list and the guide

`GET /catalog?have=<version>`

```json
{"version": "9f2c41d0a7b3e855", "changed": true, "guide_version": "1798119433",
 "categories": [{"id": 4, "name": "Sports", "hides": null, "sort": null, "games": null, "channels": [
     {"feed_id": 140002, "name": "ESPN", "number": 12, "kind": "channel", "logo": "/api/player/v1/logo/31"}]}],
 "on": {"140002": {"now": {"start": "...", "stop": "...", "title": "...", "sub_title": "", "description": "", "category": ""},
                   "next": null}},
 "events": {"140002": {"state": "events", "guide": true, "events": [
     {"start": "...", "stop": "...", "day": null, "title": "Gulls @ Bears", "from": "guide",
      "game": {"id": 812, "name": "Gulls at Bears", "league": "NHL", "short": ""}}]}}}
```

- `hides` on a category is `{"hours_before": 2}` when its channels with nothing on are to be hidden, else `null`. The channels stay in the list, with their numbers: hiding them is the TV's to do, by `shown` below. `hides` in `hello`'s `capabilities` says a server has it.
- `sort` on a category is `"event_start"` when its sports channels are to be listed by when their games start, else `null`. Leave a category with a value you do not know as it came. The channels are sent in the order every player gets, with their numbers: sorting them is the TV's to do, as below. `event_sort` in `hello`'s `capabilities` says a server has it.
- `games` on a category is `{"hours_before": 2, "name": true, "one_row": true}` when its sports channels' rows go by their games, else `null`, as below. `game_rows` in `hello`'s `capabilities` says a server has it.
- `kind` is `channel`, `merged`, `sports`, `up_next` or `pip`.
- `logo` is a path on this server, or `""`. Fetch it with the token.
- When `have` is still the version, `changed` is `false` and `categories` is left out. `on` and `events` are always sent.
- `on` has an entry for each channel with a guide. Ask again when a `now` program's `stop` passes.
- `events` has an entry for every channel: what is really on it, with the filler that providers' guides are full of ("No Game Today", "Tonight @ 8:15 PM", the channel's own name every two hours) left out. `channel_events` in `hello`'s `capabilities` says a server has it.
- `guide_version` moves when a guide import finishes.

A channel's `state` in `events` is one of these. Read one you do not know as `unknown`.

| `state` | Means |
|---|---|
| `ordinary` | It is on all day, like a news channel. `events` is empty |
| `events` | `events` holds what is on now and what starts in the next 48 hours, in order |
| `quiet` | Its guide or its name says nothing is on |
| `unknown` | Neither says anything |

In a category that `hides`, each channel that can be hidden also has:

- `shown`: when it is up, as `[{"from", "until"}]` in order. Hide it at any other time. An empty list is a channel with nothing on. A channel with no `shown` is never hidden, which is every `ordinary` one and every channel of a category that does not hide.
- `over`: an event whose listed end has passed and that may still be on, with `until` for how long to say so, else `null`.

A channel someone is watching stays up, on this TV or any other player: one of its times runs from a few minutes before now to at least half an hour after. Ask again a minute before an `until` passes, so that a channel being watched does not go.

In a category whose `sort` is `event_start`, list the channels in this order. Those that tie stay in the order they were sent.

1. `up_next` channels.
2. `sports` channels with an event on now, earliest `start` first. A `sports` channel here has `over` whether or not the category hides, and an event in `over` counts as on, from its own `start`, up to its `until`.
3. `sports` channels with an event coming, earliest `start` first.
4. The other `sports` channels.
5. Everything else, whatever its `events` say.

Sort when the category is opened, and keep that order while someone is in it.

In a category with `games`, each `sports` channel's row is for one game: the one on now, else the one in `over` up to its `until` (sent here too, whether or not the category hides or sorts), else the next one once it starts within `hours_before` hours. With none, and on any other `kind`, the row stays the channel's own.

- `name`: call the row by the game's `short`, or its `name` when `short` is empty. Keep the channel's own name in sight.
- `one_row`: the `sports` channels of the category whose rows are for the same `game.id` are one row. It is the first of them in the order they are listed, and it plays that one. They all take the game from the same source. Offer the others some other way, such as holding OK. When the viewer is on one that would go under another's row, leave it until they move.

- `guide` is `false` when the channel has no guide or its guide has run out.
- An event's `from` is `guide`, or `name` when only the channel's name gives it.
- `start` and `stop` are `null` when the name gives a date but no time zone. `day` is then that date, as the name writes it, and `null` otherwise.
- `game` is the game ChannelBin matched, or `null`. Two channels with the same `game.id` carry the same game. Its `short` leaves the teams' cities out, on `sports` channels alone; it is empty on any other.
- The answer can be up to a minute old.

`GET /guide?feeds=140002,140004&from=2026-12-24T13:00:00Z&to=2026-12-24T17:00:00Z` answers `{"version": "...", "programs": {"140002": [program, ...]}}` for the channels among `feeds` that are this login's, up to 200 at a time. The guide holds nothing that has already ended, so a `from` in the past is read as now.

A program is `start`, `stop`, `title`, `sub_title`, `description`, `category`, `rating` (like `TV-PG`), and `live` and `new`, which the guide's source marks. In this answer it also has `tags`, empty for a login that is not told whole reasons: the names and colors of ChannelBin's tags found in its text: `[{"name": "Sport", "color": "#ef4444"}]`.

`GET /facts` says what ChannelBin knows of each of the login's channels, for marks an ordinary IPTV player has no way to show (`facts` in `hello`'s `capabilities` says a server has it):

```json
{"whole": true, "channels": {"140002": {
   "health": 92, "band": "great", "band_name": "Great",
   "check": {"result": "pass", "name": "Pass", "at": "2026-12-24T09:12:00Z"},
   "format": "1080p60", "bitrate_kbps": 5600, "audio": "AC3 5.1", "copies": 3, "free": true,
   "accounts": ["Home"], "recordings": [{"start": "...", "stop": "...", "state": "scheduled"}]}}}
```

- `health` is ChannelBin's score from 0 to 100, `null` for a channel it has never tested. `band` is `great`, `good`, `fair`, `poor` or `untested`, and `band_name` is that in words.
- `check` is the last health check that finished: `pass`, `warn` or `fail`. `null` when there was none.
- `format`, `bitrate_kbps` and `audio` were measured by the last check that passed. Any of them may be `""` or `null`.
- `copies` is how many channels a merged channel can play, or how many accounts can play any other. `0` when no account lists it.
- `free` is whether the channel can play this moment: an account it can play from has a connection free, or the channel is already being watched or recorded, so a play of it needs none. The rest of the answer can be up to a minute old.
- `accounts`, `recordings` and a check's `why` are there only when `whole` is `true`: the login is told whole reasons, and the TV is at home. A recording's `state` is `scheduled`, `recording`, `recorded` or `failed`.
- A merged channel's facts are those of the channel a play of it would start on. A sports, Up next or picture-in-picture channel has none and is left out, and so is a merged channel with nothing to play.

No event says when one changes. Ask again about once a minute while they are on screen.

`GET /coming` says which games are coming on each of the login's Up next channels (`kind` `up_next`), soonest first, so a guide can show the games themselves on that row (`coming` in `hello`'s `capabilities` says a server has it). In `/guide` such a channel's programs are 2-hour blocks that all carry its name.

```json
{"channels": {"170001": [
   {"id": 4821, "name": "Boston Bruins at New York Rangers", "short": "Bruins at Rangers", "league": "",
    "start": "2026-12-27T00:00:00Z", "stop": "2026-12-27T03:00:00Z", "where": "On NHL 1"}]}}
```

- `short` leaves the teams' cities out, for a small box.
- `league` is empty on a league's own channel, and the game's league on the channel for everything followed.
- `where` says where it is on, or that nothing carries it yet, in words to show as they are.
- A game that is on now is listed until its `stop`, which is an estimate.
- A channel with no games coming has an empty list. The answer can be up to a minute old. It takes a moment to work out, so do not wait for it before drawing the channel list. Ask again every 15 minutes or so, and when the guide changes.

`GET /watch-game?feed_id=<the Up next channel>&game=<id>` says which of this TV's channels to play for one of those games: `{"channel": {"feed_id", "name"}, "why_not": ""}`, or `{"channel": null, "why_not": "<sentence>"}` when it has not started or none of the TV's channels has it. Play the `feed_id` like any other. Ask on the viewer's OK, not before: the answer is for that moment. `404` when the game is no longer on that channel.

## Playing

`GET /stream/<feed_id>.ts?play=<play id>&asks=1`

The body is a never-ending MPEG-TS, the same relay an IPTV player gets, in every output mode. `play` is an id the app makes up for this play (a UUID): every later request about the play names it, and a new play needs a new id. `asks=1` says this app can put "Are you still watching?" on screen, below; leave it out if it cannot. Start a play only when a person asked for one: each start counts as the viewer picking a channel. The one exception is a player that failed on damaged video or audio: the app may open the channel again by itself, a few times, with a new `play` and `&idle=<seconds>`, how long ago the viewer last did something, so the wait below carries on.

A play that cannot start answers with a status and a sentence: `404` no such channel, `409` nothing can play it right now, `503` a limit was reached. A login with "Tell its IPTV player the whole reason" off gets a short sentence.

When ChannelBin moves the play to another channel (its feed died, a recording needed the connection, someone asked), the same response carries on with the new channel's bytes. The `play-moved` event says why. A player keeps showing what it had already loaded of the old channel first, up to a minute of it, so for a move the viewer asked for there is a quicker way: send `"reopen": true` with `move`. When the answer has `reopen: true`, drop the stream and ask for `GET /plays/<play>/stream.ts`, which starts at the new channel's first byte. A play's state and its `play-moved` event carry `reopen` too while the new channel waits, for an app that never got the answer. Open it once for each move: a second request takes it from the first. The old response ends there, so an app that sends `reopen` must follow it: a play nobody comes back for ends after about 30 seconds. `reopen` in `hello`'s `capabilities` says a server has it.

## Events

`GET /events` is a server-sent event stream. Hold it open while the app runs.

| Event | Data | Meaning |
|---|---|---|
| `play-started` | a play | The play is on a channel: at its start, and when it comes back to one from a waiting screen |
| `play-moved` | a play, plus `from`, `to`, `reason`, `text` | It moved to another channel. `text` says it in a sentence, naming the accounts when both channels have the same name ("another copy" for a login that is not told whole reasons). `reason` is `moved_by_tv` when this TV asked for it, so an app that already showed the answer to its `move` can stay quiet. It is `moved_along` when somebody else on the same connection to the provider asked and this play was moved with theirs, so show `text`: nobody at this TV pressed anything |
| `play-waiting` | a play | It is on a waiting screen or a card. `text` says what it waits for |
| `play-showing` | a play | It is showing an Up next picture |
| `play-ending` | a play, with `ending` | "Are you still watching?" is up. Show it with a countdown |
| `play-kept` | a play | The question is gone: it was answered, or the owner changed the wait. Take it down |
| `play-live` | a play, with `rewind` | A play that was paused or behind is at live again, and `rewind.note` says why |
| `play-commercials` | `{"play", "feed_id", "commercials"}` | What ChannelBin found of the commercials on the play, below. Only to an app that asked |
| `play-ended` | a play, with `reason` and `text` | It ended. Show `text` in place of a dead picture |
| `catalog-changed` | `{"version"}` | Fetch `/catalog` again |
| `guide-changed` | `{"version"}` | Fetch again whatever guide is on screen |
| `recordings-changed` | `{"version"}` | Fetch `/recordings` again. Only sent to a login that may watch recordings |
| `messages-changed` | `{"version"}` | Fetch `/messages` again: one was sent, answered, deleted or ran out |
| `settings-changed` | `{"version"}` | Fetch `/settings` again, unless that is the version you hold. A change this TV sent comes back this way too |

A play is `{"play", "feed_id", "state", "channel", "moves", "move_offered", "move_why", "text", "ending"}`, with `reason` (a code) once it has ended, and `detail` for a login that is told whole reasons. `move_offered` is whether the play has another channel to go to right now; when it does not, `move_why` may say why in a sentence. On a guest's login that may not move a play it is always `false`, with a `move_why` that says so. `state` is `starting`, `streaming`, `waiting`, `showing`, `card` or `stopped`.

`ending` is `null`, or while the question is up `{"why": "not_watching", "seconds": 272, "text": "Are you still watching?"}`, with the seconds left to answer.

Events say that something changed; the routes say what is true. Nothing is replayed after a reconnect: fetch `/catalog?have=`, `/messages` and `GET /plays/<play>` and carry on. An event can arrive up to half a second after the change. A comment line arrives every 15 seconds; a stream that ends by itself means the TV was removed, its login was turned off, the API was turned off, or something about it changed (what a guest's login may do, the login's recording switches, the public port's switch). Open it again: a TV that may no longer listen gets a `401` or a `404` then, and any other is told what is true now.

## "Are you still watching?"

A TV left on holds a connection. Each login has a wait, 4 hours unless its owner changed it. Once that long has passed since the viewer last picked something, ChannelBin sends `play-ending`, and 5 minutes later it stops the play with `reason: "not_watching"` unless someone answers with `POST /plays/<play>/still-watching`. The picture carries on until then.

Starting a play, the answer and a `move` this TV asks for each start the wait again. A play started with `idle` carries on the wait instead; a server that does not know `idle` starts it again. Nothing ChannelBin does by itself does: not a move to another channel, a waiting screen, or a new event stream. ChannelBin keeps the time, so show the countdown from `seconds` and wait for `play-ended`. After a reconnect, `GET /plays/<play>` says whether the question is up.

An app that did not send `asks=1` is never asked and never stopped for this. `still_watching` in `hello`'s `capabilities` says a server has it. Playing a recording is not covered.

## Pause and rewind of live TV

ChannelBin can keep the last few minutes of a channel while a TV watches it, so the TV can pause, skip back and go back to live. Its owner switches it on, for everyone and for each login. An app says it can do this with `rewind=1` on the stream request, and `rewind` in `hello`'s `capabilities` says a server has it.

The play's state then carries `rewind`: `{"on", "why", "kept", "back", "live", "behind", "paused", "note", "turn"}`. `on` is whether this play can be paused now, and `why` is the sentence when it cannot. `kept` is the seconds ChannelBin keeps and `back` how far back from live it can take the play now, which grows by itself up to `kept` or a little more. `live` is false while the play is behind live.

"Behind live" always means behind the newest of the channel ChannelBin has received, by the stream's own clock. A picture that was never paused is already behind that, often by most of a minute: an IPTV provider opens a channel with many seconds at once and a player loads ahead. So ChannelBin counts from where the picture is. The app says where that is with `position`: how many seconds into the response it is reading the picture is, which is a player's own position in a stream that starts at 0 (Media3's `currentPosition`).

- **Pause:** `POST /plays/<play>/pause` with `{"position": 41.2}`, then stop the player. The answer's `behind` is how far behind live the picture is. Nothing else changes: the response stays open and ChannelBin holds the place. `409` with a sentence when this play cannot be paused. To play again, `POST /plays/<play>/play` and start the player; send `{"auto": true}` when it played on by itself. A paused play is not cut for reading nothing.
- **A long pause:** when the pause has lasted `kept` seconds, play on by yourself and show a countdown to that moment while paused. ChannelBin keeps a little more than `kept`. A play still paused after that is put back at live, and is then a player that reads nothing like any other.
- **Skip:** `POST /plays/<play>/seek` with `{"position": 41.2, "by": -10}`: ten seconds back from the picture (forward is positive). `{"behind": 90}` asks for a place by how far behind live it is, and `{"behind": "live"}` for live. The answer is the play's state with `behind`, how far behind live it landed (a skip lands on the keyframe at or before the place asked for, or the oldest one kept when more was asked than there is), and `reopen`. With `reopen: true`, drop the stream and ask for `GET /plays/<play>/stream.ts`, as after a `move`. Less than 5 seconds behind is live. `409` with a sentence when nothing is kept to go back to yet.
- **How far behind the picture is** between those answers is the app's to keep: the last `behind` a pause or a skip answered, plus the time spent paused since. `rewind.behind` in the state is where ChannelBin is sending from, which is ahead of the picture by what the player has loaded.
- **`play-live`:** ChannelBin put a play that was behind back at live, in the response it has: the channel was switched, the pause ran past what is kept, the settings changed, or its folder failed. `rewind.note` is the sentence to show, and `rewind.turn` counts these.

Pause, play and a skip are presses of the remote, so each starts the "Are you still watching?" wait again. Changing channel is a new play and lets go of the old one's place. A pause the app made by itself (below) is sent with `"auto": true` and starts nothing again.

## Commercials

ChannelBin can work out which seconds of a live channel are commercials while a TV watches it, for the app to show and to turn its sound off for. It is a beta, for sports. Its owner switches on the looking and the muting apart. An app asks to be told with `commercials=1` on the stream request, or `commercials=everything` when its viewer wants it on every kind of show and not only sports, which has ChannelBin look whatever is on. That is asked once for a play: a viewer who changes it has it from the next channel they open. `commercials` in `hello`'s `capabilities` says a server has it.

The app is then sent `play-commercials`, as soon as a commercial begins or ends and about every 2 seconds besides. `GET /plays/<play>` has the same `commercials` with all of it. Apart from `response`, every number is seconds into the response the TV is reading, which is a player's own position, as `position` is above.

| Key | Meaning |
|---|---|
| `response` | Which response of the play the numbers are for. Another number is another response (after a `move`, a skip, or back to live): forget everything held, and while a new response is being opened ignore the old one's number |
| `on` | Whether the channel is being looked at now. `why` is a sentence when it is not. What you were told before stays true: a source that stops or is replaced leaves you holding pictures that were answered already |
| `mute` | Whether the owner lets TVs turn their sound off for it |
| `sport` | Whether what is on counts as a sport. Only said while `on` is true: keep the last one for what you hold |
| `answered` | How far the answers have come. Past it nothing is known yet. Null before the first one |
| `learning_until` | The detector goes by how the channel has looked and sounded so far. Before this, its answers mean less |
| `spans` | `[{"from", "to", "is", "unsure"}]`, oldest first. `is` is `show`, `ad`, or `ad_beside_show` for a commercial that shares the screen with the show. More may come: treat one you do not know as the show. `unsure` is that the detector was not sure |
| `from` | Put `spans` in place of whatever you hold from this moment on, and keep what you hold before it |

An answer comes 11 to 13 seconds after the picture it is about has reached ChannelBin, and is never changed. A picture that is further behind live than that is always reached by its answer in time. One that is not needs the app to wait: pause for the seconds it is short with `POST /plays/<play>/pause` and `{"position": 41.2, "auto": true}`, say on the screen why, and play on by yourself. Best done during a commercial, where nobody misses anything.

Turn the sound off only for a second you hold as `ad`. Whatever is not known (past `answered`, no event for a while, a new response) is the show, with its sound on. When someone turns the sound back on by hand, send `POST /plays/<play>/ad-sound` with `{"sound": true, "position": 41.2}`: it is kept beside the answers, to see where they were wrong.

## Messages

Whoever runs ChannelBin can write a message to the people watching ("Restarting in 5 minutes"). `messages` in `hello`'s `capabilities` says a server has them.

| Request | Answer |
|---|---|
| `GET /messages` | `{"messages": [{"id", "text", "sent"}]}`: what this TV is to show, oldest first. Ask at start, when the event stream opens, when the app comes back to the front, and on `messages-changed` |
| `POST /messages/<id>/read` | Someone pressed OK. Answers the messages left, or `404` when it was deleted meanwhile: take it down either way |

Show each until a person answers it, over whatever is on screen, and take down one that is no longer in the list. `text` may hold line breaks. Each TV answers for itself: a message read on one TV of a login is still shown on its others. Send `read` only for a press, never for having drawn it.

## When ChannelBin restarts

A restart ends every play. The app is what brings it back: ChannelBin remembers no play across one.

- **Before it.** With warning, each TV that is on is sent a message saying so, in `GET /messages` like any other. ChannelBin deletes it as it starts again, so ask for `/messages` when it is back and the notice goes by itself.
- **As it stops.** A play may end with `reason: "shutdown"`. The event can be missed, and a crash sends none: a stream that ends or fails with `GET /plays/<play>` unanswered, or answered `404` for a play that had been on screen, means the same.
- **Until it is back.** Ask `GET /hello` every 2 seconds or so. `instance` is another text each time ChannelBin starts, so after a `shutdown` wait for one that is not the one you knew: the old one goes on answering for a moment. `instance` in `capabilities` says a server has it.
- **Then** start the channel again with a new `play` id and `idle`. Do not ask for the old `play` id again: the new ChannelBin would start it as a new play.

Do not start it if the viewer has left the channel meanwhile, and stop trying after a while.

## Settings

ChannelBin keeps a copy of what each TV is set to show, so it outlives the app and can be changed on the IPTV Output page. `settings` in `hello`'s `capabilities` says a server does. ChannelBin does not know what the settings are: the app says which it has, and the website draws those in the app's own words.

| Request | Answer |
|---|---|
| `GET /settings` | `{"version", "values": {"guide_hours": 3}}`: only what is not as the app comes. `values` is `null` when ChannelBin has nothing for this TV |
| `POST /settings`, body `{"values": {...}, "offers": [...]}`, either or both | The same, as it then stands. In `values` send only what changed, with `null` for a setting put back as the app comes |

An offer is `{"key", "group", "label", "about", "kind", "default"}`. `kind` is `switch` (true or false) or `choice`, which adds `"choices": [{"value", "label"}]`. The website shows the settings in the order sent, under each `group`. A key is up to 60 lowercase letters, digits, `_` and `.`; a value is true, false, a whole number or a text; a TV has 200 settings at most.

- When the event stream opens, ask. If `values` is `null`, send every setting the app has. If not, show what it says: a setting it does not name is as the app comes. Send `offers` once each time, since the app may have been updated.
- Each setting stands by itself and the last change to reach ChannelBin wins. Remember what was changed while ChannelBin was out of reach, keep showing it, and send it when ChannelBin is back.
- Ignore a key or a value the app does not know. ChannelBin keeps it.
- Never send the server's address or the token.

A new TV can be given the settings of another TV on its login when it is paired, so `values` may hold something the first time it asks.

## A newer version of the app

ChannelBin can hold one build of ChannelBin TV for its TVs to update from. A person uploads it on the TVs card.

| Request | Answer |
|---|---|
| `GET /app` | `{"version": "0.4.0", "version_code": 7, "sha256": "...", "size": 10900000}`, the build held. `404` when there is none |
| `GET /app/download` | That APK. Check it against `sha256`: a new build can be uploaded between the two requests |

`app_update` in `hello`'s `capabilities` says a server has these. Compare `version_code` with the app's own and install only a higher one. Android refuses an APK signed with a different key.

## What the app sends

| Request | What it is |
|---|---|
| `GET /plays/<play>` | The play's state, as above |
| `POST /plays/<play>/readings` | Every 10 seconds, what the app is drawing. Answers `{"kept": [the keys kept]}`. Any of: `fps`, `dropped_frames`, `buffered_seconds`, `stalls`, `stall_seconds`, `first_picture_seconds`, `width`, `height`, `speed`, `position_seconds` (numbers) and `decoder`, `audio_decoder`, `state`, `video`, `audio` (text). Shown on the IPTV Output page beside the relay's own numbers, and kept with the play's line in Recent plays for as long as that is. Nothing acts on them |
| `GET /plays/<play>/move-options` | What the "Problem with this channel?" panel offers: `game`, `reasons`, `keeps` (the answers for how far to avoid the channel, in order, each `{"code", "label", "sub"}`: send `code` back as `keep`, and show `label` after "Avoid this channel for" with `sub` under it) `keep_fixed`, and `keep_default`, the `keep` answer to start on (`game` when the play has a game, so flipping back does not land on the same bad channel; `play` when it has none), `channel_id` and `channel`, the channel the panel is opened on and its name, the first to send back with `move`, and for a login that is told whole reasons `streams` (every account's copy of the channel) and `play_account`. `keep_fixed` is `true` on a guest's login whose answer the owner set: `keeps` then holds that one answer, so show it and offer nothing to pick. `409` with a sentence when the play has nowhere to go, `403` with one when the login is a guest's that may not move a play |
| `POST /plays/<play>/move` | Move it. Body: `keep` (`play` for just this play, or `game`, `league`, `sport`, `all`, `last`, `hide`), `reach` (`stream` or `one`), `reason`, `note`, and optionally `channel_id`, the channel the panel was opened on, so a play that has moved by itself since is not moved again, and `reopen` (above). Answers `moved`, `moved_to`, `message`. The same answers the website's dialog gives and keeps. Several players on one channel share one connection to the provider: a `move` from a login that is not a guest's also moves the others on it who have another channel to go to, and `message` does not say that anyone else was watching. A guest's moves only its own play. On a guest's login ChannelBin holds the TV to what the owner allowed: `403` when it may not move a play, and with `keep_fixed` the owner's answer is used whatever `keep` and `reach` say |
| `GET /plays/<play>/stream.ts` | The play again on a new response, once, after a `move` whose answer (a refusal's too) said `reopen: true`. Same body as `/stream`. `409` when there is nothing to open again |
| `POST /plays/<play>/still-watching` | The answer to "Are you still watching?". Answers the play's state, or `409` when it came too late |
| `POST /plays/<play>/pause` | The TV paused its live play (above). Body `position`, and `auto` when the app did it by itself. Answers the play's state with `behind`, or `409` with why it cannot be paused |
| `POST /plays/<play>/play` | The TV plays again after a pause. Answers the play's state |
| `POST /plays/<play>/seek` | Start the play again `by` seconds from the picture at `position`, or `behind` seconds behind live, or at `"live"`. Answers the play's state with `behind` and `reopen` |
| `POST /plays/<play>/ad-sound` | Someone turned the sound back on during a commercial, or off again. Body `sound` (true or false) and `position`. Answers `{"kept"}`, false when the channel is not being looked at any more |
| `POST /plays/<play>/stopped` | The viewer left. Body `{"why": "changed_channel" \| "closed" \| "gave_up" \| "back"}`. Send it before starting the next play, so the connection is free at once. Answers the play's state |

A TV reads and moves only its own plays: another TV's play id answers `404`.

## Recording, and watching recordings

A login has two switches on its form on the IPTV Output page, both off until its owner turns them on: "TVs on this login can record" and "TVs on this login can watch recordings". `hello` says which are on (`may`), so the app hides what it may not do; every route below answers `403` with a sentence when its switch is off, whatever the app sends. `record` and `recordings` in `capabilities` say a server has these routes at all.

A program in `/catalog`'s `on` and in `/guide` carries `id`, the listing's own id, or `null` for a program of ChannelBin's own channels.

| Request | Answer |
|---|---|
| `GET /record-options?feed_id=` (and `&program=<id>` for a program other than the one on now, or `&game=<id>` for a game of an Up next channel, from `/coming`) | What Record offers there, each already planned: `{"options": [...], "held": {...}}`. An option is `{"what": "program" \| "game", "id", "title", "sub_title", "line", "start", "stop", "starts_now", "verdict": "ok" \| "warn" \| "hard", "warnings": [sentences], "default", "refused", "takes_this_play", "takes_text"}`. `refused` is a sentence when this login may not make it (it would run more of the login's own recordings at once than the login may play streams). `held` (`{"recording", "state", "line"}`) says a recording of it already exists: show that in place of Record. `409` with a sentence when nothing there can be recorded |
| `GET /plays/<play>/record-options` | The same, for what this TV's play is showing. `takes_this_play` and `takes_text` then say what recording it now would do to the picture |
| `POST /record`, body `{"id", "feed_id", "accept": ["warn"], "play"}` | Make the recording. Always show the option, its warnings and `takes_text` and ask first; `accept` lists the verdicts the viewer read and pressed Record over. ChannelBin plans it again: when the plan is now worse than what was accepted nothing is made and the answer is `409` with the new `option`. On success: `{"recording": {...}, "text": "Recording NFL Football until 7:30 PM."}` |
| `GET /recordings` (`?limit=`, `?before=<id>` to page the finished ones) | `{"version", "recording": [...], "finished": [...], "more_finished", "scheduled": [...]}`: what is recording now, what finished (newest first) and what is scheduled (soonest first). Built from ChannelBin's own records: no file is touched |
| `POST /recordings/<id>/play`, body `{"offset": 0}` or `{"offset": "live"}` | Play it. Send this on the viewer's OK and never before: it wakes the storage, which can take ten seconds or more, so say so on screen from the first second. Answers how to play it, below, with `duration` and `opened_seconds`. Every refusal is a sentence to show |
| `GET /recordings/<id>/file` | A finished recording's own file. Range requests are answered, so the player seeks in it. It answers only for a recording `play` handed this TV as a file, for twelve hours after that press; `409` before then |
| `GET /recordings/<id>/hls/<session>/index.m3u8`, `.../<segment>` | A pipeline play's playlist and segments. Fetching the playlist keeps the play alive; one nobody fetches ends after a few seconds |
| `GET /recordings/<id>/hls/<session>/state` | `{"session", "state": "starting" \| "ready" \| "stopped", "source_done", "following"}`, with `reason` and `text` once it has stopped |
| `POST /recordings/<id>/hls/<session>/stop` | The viewer left: the play ends at once |
| `POST /recordings/<id>/cancel`, body `{"keep": true \| false, "expect": "scheduled" \| "running"}` | Take back a recording a TV on this login made, and no other. One that has not started is taken off the schedule. One that is recording is stopped, keeping what was recorded (`keep: true`) or deleting it (`keep: false`). Send `expect`, the `cancel` value the prompt was shown for: a recording that has moved on since answers `409` and is left alone |

A recording in a list is `{"id", "title", "sub_title", "name", "channel", "start", "stop", "length_seconds", "state", "text", "can_play", "why_not", "cancel", "from_tv"}`. `state` is `scheduled`, `recording`, `paused`, `retrying`, `finishing`, `finished`, `failed` or `stopped`. `cancel` is `scheduled`, `running` or empty: what this TV may take back. A login that may watch sees every recording, not only those from its own channels.

Why a recording cannot be made or played is told in full only to a login that is told whole reasons, at home: the full sentence can name an account, another recording or a folder. Every other TV gets a short sentence for the kind of refusal.

`play` answers one of two ways:

- `{"kind": "file", "url", "mimetype"}`: a finished file this TV can decode. Play the address with the TV's token; a skip is the player's own Range request.
- `{"kind": "hls", "url", "session", "landed"}`: a pipeline play, for a file the TV cannot take as it is and for a recording that is still being written (`capturing`, `following`). A skip is another `play` with a new `offset`; `landed` is where it really starts, since a seek lands on a keyframe. A play that follows the file being written ends when the recording starts a new segment (`reason: "segment_changed"`): ask `play` again from the same place. Each TV has one such play at a time, apart from the website's and every other TV's.

**The recording comes first.** If the recording's stream stalls while a TV follows its file, the play ends (`gave_way`) and `play` answers `409` until the recording starts its next segment. A second stall within ten minutes ends it for good (`recording_first`, "Stopped so the recording can carry on."), and the part being written is not played again until the recording has finished.

**A recording a login made is one of its streams while it records.** On a login that plays one stream at a time, no other channel plays until the recording is done: the refused tune-in carries `recording: {"id", "title", "same_channel"}` so the app can offer "Back to the recording", and `same_channel` says the channel asked for is the one being recorded. That answer stands for as long as the recording does, so do not ask again by yourself. The channel being recorded is the one that usually does play: ChannelBin is already receiving it, so the tune-in is played from the recording, uses no connection of its own and adds nothing to the login's streams. It is refused with `same_channel` when the recording cannot be played from just then: while it is paused or retrying, between a stall and its next segment, or after its stream stalled twice with someone watching. A recording is never held back by the limit: when one starts and the login is already at its limit, its newest live play ends with `reason: "own_recording"` and `recording: {"id", "title"}`. A play whose connection its own login's recording took (`reason: "preempted"`) carries `recording` the same way.

## From outside the home network

ChannelBin's pages stay on the home network. For a TV in another house, ChannelBin has a second port, the public port, that a reverse proxy puts on the internet (README, "Sharing ChannelBin over the internet"). The player API answers there once "ChannelBin TV answers on it" is on in Settings, Integrations, Public port (`integrations.player_api.public`). The whole API is there, at the same paths, the app's own updates included. Four things differ from home:

- **https only.** A request that did not reach the reverse proxy over https answers `403 {"error": "..."}` on every route, `hello` included, with a sentence to show on the address screen. ChannelBin learns how a request arrived from its reverse proxy, so "The public port is behind a reverse proxy" has to be on.
- **No page to scan.** `pair` answers `outside: true` and an empty `pair_path`. The person at the TV reads the code out, and whoever runs ChannelBin types it into Add a TV at home.
- **Short reasons.** A refused play, an ended play's `detail`, a refused move and the accounts in `move-options` are left out or shortened as for a login that is not told whole reasons, whatever the login says.
- **A wrong token counts on `hello` too**, toward the same lockout as everywhere else. `pair` and `pair/poll` still answer a locked-out address.

A token is kept for the address it was paired at. Do not send one to an `http://` address outside the home network.

A reverse proxy must pass the stream and the event stream on as they arrive (nginx: `proxy_buffering off`) and must not close a quiet connection in under 15 seconds, which is how often the event stream sends its comment line.
