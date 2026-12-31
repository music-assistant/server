# AI Controller

This package holds the default AI engines the features of Music Assistant use, the shared way to call the text engine, and AI search.

## Package Layout

- `controller.py`: `AIController` (domain `ai`), with the settings of the default engines, the API commands and the door to the text engine.
- `search.py`: AI search: the prompt, the limits per user, the cache and the check of the reply.
- `helpers.py`: the call limit, the gate that holds the limits and the back off of one engine, and the errors that the door and AI search share.

## Default Engines

An engine comes from a plugin, such as the Home Assistant plugin with an AI task entity. There is one default engine of each kind: text, speech and image. A feature follows the default unless its own setting picks another engine. The first engine that shows up is adopted as the default. A default that is gone is reported as missing and never replaced by another engine, because each engine has its own costs and sends its input somewhere else. `music_assistant/helpers/plugin_engines.py` finds and resolves the engines.

## The Door to the Text Engine

`AIController.query_text_engine` sends a prompt to a text engine and returns its reply. A feature with an engine setting of its own gives the engine to ask, without one the prompt goes to the default text engine. A caller can also say that the engine may or must search the web for the reply; an engine that can not search the web replies without a search. An engine can cost money per call or run on a small machine at home, and a plugin only promises "one text in, one text out". So the door adds what every caller needs:

- **A deadline**, set by the caller. The call is cancelled when it passes.
- **A ceiling** of 10 calls in any minute per engine, so a loop or a busy household can not run up a bill. The number is fixed: no engine tells its own limit up front.
- **Room for people.** A call no person waits for, such as the description of a playlist, is a background call. Those can use 5 of the 10 calls, so a long run of them does not keep the engine from someone who waits for an answer.
- **A back off** for an engine that keeps failing. A first error can be a hiccup, so the engine can be called again right away and a second attempt of a feature reaches it. From the second error in a row the engine is not called for 60 seconds after each error, until it replies again. An engine that asks for a wait gets it on its first error too: at least 60 seconds and at most a day. A dropped connection to the engine counts as an error. A passed deadline counts as neither an error nor a reply, as a slow reply says nothing about the next one. The same holds for a request the engine refuses and for a reply that can not be used (an `InvalidDataError`): the engine works, so the next request can do well.
- **No content in logs or errors.** A prompt can hold what a user typed, and the error text of an engine can quote its reply. Only the uid of the engine and the class name of the error are logged, and the error a caller gets carries no text of the engine.

What happens when there is no room depends on who waits:

| | A person waits | Background call |
| --- | --- | --- |
| Limit reached | Fails at once with a "busy" error | Waits for its turn, first come, first served |
| Engine backs off | Fails at once with a "busy" error | Fails at once with a "busy" error |

The wait of a background call is not part of its deadline, which covers the reply of the engine only. A background call that waits is refused when its turn comes if the engine started to back off in the meantime, or is gone by then, such as when its plugin was disabled.

The error for an engine that failed tells how long the engine is not called, if at all, so a feature with a queue of its own can pause for that long. The limits and the back off are kept in memory, per engine, and only callers that go through the door count.

## AI Search

AI search helps with a text that an ordinary search finds nothing for, such as a description or a badly misspelled name. It asks the text engine once what the text most likely means and returns at most three searches: a media type, a name, an artist and the text to search for.

- **On request only.** Nothing is sent to an AI until the user asks for it. The ordinary search never calls AI search.
- **Only the typed text leaves the server**, with the media types to choose from. No library, no history and no user name.
- **Only where it can help.** The app gets the media types AI search can suggest along with the name of the engine, so it can leave out the offer for the others, such as playlists and genres.
- **A guess is a search, never an item.** An engine can make up a title. The app runs an ordinary search for the suggestion, so a made-up title finds nothing. Nothing is played.
- **Members only.** A guest does not spend the AI budget of the household, and a service account has no person behind it who asked.
- **Nothing is logged.** Neither the typed text nor the reply is logged by AI search, at any level: what someone searches for is personal. The API connection logs the messages of every command at its verbose level, those of AI search included.

The reply is untrusted. A reply that is not the JSON the prompt asks for counts as a failure of the engine: the user gets an error and can ask again at once, as there is no back off for it. A candidate with another media type or an unusable name is dropped, and so is one that searches for just what the user typed or for the same text as an earlier candidate, such as an album named after its title track. A name or artist with a link is unusable too, because the ordinary search opens a link as an item. When no candidate is left, the answer is empty.

The text to search for is "artist - title" for a track or an album, the form in which the ordinary search looks for the title by that artist. The other types are searched by name: the library does not find an audiobook by "author - title".

### Limits

| Limit | Protects |
| --- | --- |
| Text of 3 to 200 characters, with a letter and without a link | The engine, from texts that describe no music |
| 6 calls in any minute, per user | The other users, whose calls share the ceiling of the door |
| Deadline of 30 seconds | The user, who waits in front of a search window |
| Reply of at most 4,000 characters, names of at most 200 | The server and the app, from an engine that goes on and on |

A user who no longer waits for an answer can ask something else at once: the calls of one user can run at the same time.

An answer is kept in memory for up to an hour, an empty one too, so asking the same again costs no call and counts for no limit. A full cache drops its oldest answer sooner, and a failure is not kept. The key holds the prompt version, the engine, the text and the media types. The kept answers hold no user, are shared between users and are gone after a restart.
