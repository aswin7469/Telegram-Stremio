# Enhancements on Caitlin

Features and behaviour changes on the `caitlin` branch, on top of the [upstream features](../README.md#-key-features) from `master`.

[← Back to README](../README.md)

## 🌐 Public library

- 🗂️ **Library website** at `/library`, with a page for each title
- 🔎 **Search, language chips, filters and sorting** (Popular or Latest Releases)
- 🎭 **Cast, director, reviews and related titles** (Trakt when a key is set, TMDB as fallback)
- 🏷️ **Release tags:** Upcoming, Upcoming in OTT, Upcoming in cinemas and In cinemas
- ⚠️ **CAMRip awareness:** warns when a title is out on OTT but only a CAMRip is indexed
- 📩 **Request buttons** that open the bot. Only users with access can send a request
- 🖼️ **Optionally hide titles with missing posters**

## 📡 OTT Radar

- 🗓️ **`/ott`** shows this week's releases and upcoming movies and episodes
- 🔔 **`/notify` and `/watchlist`** let users follow titles and get told when they release
- 🌍 **Earliest release in any country** counts, refined with Trakt when a key is set

## 🎬 Matching and ingestion

- 🧠 **Better release-name matching:** handles `.` `_` `-` separators, uploader tags, promo lines, years and sequel numbers
- 📝 **Retries with the file name or caption** when the first one doesn't match
- 📚 **Learns from your TV corrections** made in the dashboard
- 📐 **Resolution rules:** choose which resolutions to ingest, and whether unknown ones are allowed
- 🧹 **Advanced file filtering:** skips near-duplicates by comparing edition, source, codec, HDR and audio tags
- 🎞️ **Multi-part videos** (`part1`, `cd1`) listed as separate streams
- ✍️ **Optional caption cleanup** with filename, title, size and metadata link
- 🔁 **Missed-post recovery** after a restart (needs a user session)
- ⏯️ **Interrupted scans and imports resume** on startup
- 🔘 **Auto ingestion on/off** for each AUTH channel
- 🔢 **Scan a message-ID range** instead of the whole channel

## 🖥️ Dashboard

- ↕️ **Sort media** by recently modified, recently added or largest files
- 🔗 **Search by private Telegram post link** (`t.me/c/...`)
- ☑️ **Bulk actions:** delete titles or add them to a catalog
- ➕ **Batch manual add** from JSON, and message-link ranges with ordered episodes
- 📺 **Episode coverage** showing which episodes of a series are missing
- 📥 **Import media** from a source channel into a manual-add channel
- 📤 **Export media** to destination channels by resolution, with incremental sync
- 🚨 **Cleanup alerts** when maintenance scans find something to review

## 👥 Users and requests

- 🧭 **Subscriber menu** in the bot with setup and help screens
- 🗂️ **Nuvio collection picker** to copy only the collections you want
- 🎟️ **Free access requests** with a set number of days and a custom approval message
- 📨 **Request from the stream list** when a title isn't in the library, with a message to admins
- 📣 **Broadcast messages** to users, shown as cards in the stream list
- 💬 **`/message` and `/inbox`** for the owner, with optional forwarding of subscriber messages
- 📤 **User uploads:** send a video to the bot to index it (`/imdb` to set the title)
- 📊 **`/stats`** for server and library figures

## 🎨 Posters and announcements

- 🖼️ **Pictorium and PosterPlus** poster providers
- 📢 **Selectable poster source** for announcements
- ⚠️ **CAMRip warnings** on announcements and in the stream list

## 🛠️ Operations

- 🌍 **DC-aware bot streaming:** prefers bots in the file's DC, then nearby DCs, then the rest
- 🧾 **Log channel** served by a separate bot
- ⏸️ **Maintenance pauses while users are online** and resumes after five idle minutes
- 🔍 **Low-quality scan** runs at startup and every 24 hours (it only reports, nothing is deleted)

## 🔄 Behaviour changes from upstream

- The addon is named **CaitlinStreamTG**.
- A **missing episode** can be requested on its own. A new episode closes only the title request or the request for that exact episode.
- **Range imports** keep every file and never replace one another.
- **Parts of one video** never replace each other.
- In **replace mode**, a new file replaces only the copies it fully covers.
- **Admin messages** are pinned above media streams.
- **Pagination across multiple storage databases** no longer repeats or skips titles.
- **Maintenance pausing** is on by default.

---

> [!WARNING]
> ⚠️ Most of the custom additions are LLM-assisted and picked from other forks for my personal needs. Use them as references only.
