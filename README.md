# jtec-mcp

Tools that let an AI assistant such as Claude run a self-hosted homelab's
services for you: find an album on Soulseek, check how downloads are going,
answer a peer's chat, and (soon) import music into Aurral.

It is an [MCP](https://modelcontextprotocol.io) server. Rather than handing the
assistant raw REST APIs, each tool does one real step of a task and returns a
short answer. "Find me a complete lossless copy of this album" is one tool
call, not a dozen requests and a page of JSON.

## What it can do

| Service | Tool | |
| --- | --- | --- |
| [slskd](https://github.com/slskd/slskd) (Soulseek) | `slskd_search_album` | Search for an album and list complete copies, best first: all tracks present, lossless, and a peer who can send it now. |
| | `slskd_downloads` | How downloads are going, per peer and album folder. |
| | `slskd_conversations` | Unread private messages, such as peers asking a question before they share. |
| | `slskd_download_folder` | Download one of the search's folders (by its number), so the whole album comes from one peer. |
| | `slskd_clear_downloads` | Tidy finished (or failed, or stuck) entries from the transfer list; dry run by default. |
| | `slskd_delete_download` | Delete a downloaded folder from disk (a duplicate, or one already imported) and its finished transfer entries; dry run by default. Needs slskd's `remote_file_management`. |
| | `slskd_retry_downloads` | Retry failed downloads file by file (by transfer id, or every failed one), without requeueing the rest of the folder. |
| | `slskd_reply`, `slskd_acknowledge` | Answer a peer's message (e.g. an anti-bot question), or mark it read. |
| [Aurral](https://github.com/lklynet/aurral) (music library) | `aurral_album` | One album at a glance (by id, MusicBrainz ID or album link): what's missing, which folders hold its files, and other albums with the same title, the signs of a mixed or split album. |
| | `aurral_import_folder` | Bring a downloaded folder into the library (hardlinked by default); checks only, unless told to go ahead. Optionally calls a webhook afterwards (`import_webhook_env`), e.g. to start a Music Assistant sync. |
| | `aurral_album_jobs` | An album's download jobs with each one's source and Soulseek peer: whether it's being pieced together from many peers, and what's still running or blocked. |
| | `aurral_queue` | The whole download queue: counts by status, what's downloading, hourly done/failed, rate and ETA for what's pending, and which albums and errors are behind recent failures. |
| | `aurral_search` | Find artists and albums (with their MusicBrainz IDs) and whether they're already in the library. |
| | `aurral_set_monitored`, `aurral_set_edition`, `aurral_cancel_album_downloads`, `aurral_refresh` | The steps around an import: pause monitoring, pick the edition, stop Aurral's own downloads (including old jobs the album cancel misses), rescan. |
| MusicBrainz (via [Lidarr's metadata server](https://api.lidarr.audio), no key) | `metadata_album` | An album's editions and track list with durations: the titles to search Soulseek for, and the edition a downloaded copy matches. |
| [Sonarr](https://sonarr.tv), [Radarr](https://radarr.video), Lidarr, Prowlarr, Whisparr, Chaptarr | `arr_status` | Version, health warnings, queue counts and free space, for one app or all of them: the check after an upgrade. |
| | `arr_queue` | What's downloading, with each download's state in qBittorrent alongside; stalled torrents get a swarm check (e.g. everyone stuck at 64% behind a seed that never sends). |
| | `arr_item` | Find a series, film, artist or author, with its files and recent history: grabs, imports, failures and why. |
| | `arr_queue_remove` | Remove a stuck or fake download, optionally blocklisting it and searching for a replacement; dry run by default. |
| | `arr_import_blocked` | Radarr and Whisparr: import downloads stuck at "Manual Import required" or "Unable to parse download" against the film or scene their grab history names; skips anything ambiguous; dry run by default. |
| | `arr_search` | Search for a series (or one season or episode), film, artist or author. |
| | `arr_set_monitored` | Monitor or unmonitor items in bulk (Lidarr: their albums too); dry run by default. |
| | `arr_add` | Add a series (Sonarr) or movie (Radarr) from a `tvdb:`/`tmdb:` lookup; unmonitored with no search by default, for complete packs; dry run lists matches. |
| | `arr_import_folder` | Manually import a pack or film folder into one series or movie (hardlink copy mode), refusing unmatched files; reports audio languages afterwards; dry run by default. |
| | `chaptarr_set_book_monitored` | Chaptarr only: monitor or unmonitor single books (ebook or audiobook) by author and title, e.g. once a book reached the library another way; dry run by default. |
| Chaptarr + [FileBrowser Quantum](https://github.com/gtsteffaniak/filebrowser) | `chaptarr_import_file` | Hand Chaptarr a book file from this host (e.g. one downloaded by hand): uploads it to a FileBrowser drop folder Chaptarr can see, shows the author, book and edition Chaptarr matches, and imports it; dry run by default. |
| | `prowlarr_indexers`, `prowlarr_test`, `prowlarr_set_indexer` | Which indexers are failing and since when; test them (which also ends a failure backoff); switch one on or off. |
| | `prowlarr_search`, `prowlarr_grab` | Free-text search across the indexers for things no arr app tracks (e.g. an audiobook), sorted by seeders, without the key-bearing download URLs; send one result to Prowlarr's download client (needs one configured in Prowlarr). |
| [Music Assistant](https://music-assistant.io) | `music_assistant_sync_status` | Each provider's library sync: last run, how long it took, next run and the error of a failed one (credentials stripped from URLs), plus the upcoming track syncs in order, to spot accounts of one server colliding into its rate limit. |
| [Bitwarden Secrets Manager](https://bitwarden.com/products/secrets-manager/) (via `bws`) | `bws_secrets` | The project's secrets by key, id and note; never their values. |
| | `bws_create_generated_secret`, `bws_create_secret_from_file` | Create a secret from a value generated in the server, or from a local file in an allowed folder, and get its id; the value never passes through the agent. |
| [Audiobookshelf](https://www.audiobookshelf.org) | `audiobookshelf_audible_search`, `audiobookshelf_match` | Name audiobooks the way Audible does: find a book's ASIN (runtime, narrator, series, language), and re-match a book already in the library to it; a subtitle that only names the series position is blanked. Each takes an Audible marketplace (`region`), as some books are in one store only. |
| | `audiobookshelf_rescan` | Rescan one book after its files changed (e.g. a missing chapter added), with runtime and file count before and after. |
| Audiobookshelf + FileBrowser + slskd | `audiobookshelf_import` | Move a finished slskd download into the library as `<Author>/<Title>/` (Audible's names), scan, match to the ASIN, check the runtime against Audible's, and delete the download; dry run by default. |
| [FileBrowser Quantum](https://github.com/gtsteffaniak/filebrowser) | `files_sources`, `files_search`, `files_list` | Browse a file store: its sources (with index status and which accept uploads), name search across all of them (globs, recent files), and folder listings or one file's details and SHA-256. |
| | `files_upload` | Put a local file into a writable source; never overwrites, and skips a file that's already there. |
| | `files_copy` | Copy a file or folder between sources (e.g. one file out of a torrent into a library); never overwrites, checks the size. |
| [qBittorrent](https://www.qbittorrent.org) | `qbittorrent_torrent`, `qbittorrent_set_category`, `qbittorrent_recheck` | Any torrent's state, peers, availability and trackers, with a plain-language diagnosis of why it's stuck; moving torrents (e.g. Prowlarr grabs) into another category, with automatic management so the data follows; forcing a recheck so corrupt pieces are downloaded again. |
| [Mealie](https://mealie.io) | `mealie_import_url` | Import a recipe from its web page with the ingredients parsed and linked to Mealie's foods and units, so the servings scaler works; refuses a page already imported; flags low-confidence parses and steps that restate amounts. |
| | `mealie_recipe`, `mealie_update_recipe` | Read a recipe (servings, times, ingredients, steps, notes) and correct it: ingredients as plain lines, steps, notes, servings and times, with a dry run. |
| [Jellyfin](https://jellyfin.org) | `jellyfin_sessions` | What's playing, on which device, and whether it's direct playing or transcoding, and why. |
| | `jellyfin_playback_check` | Will this film or episode (or a whole season) direct play on the TV? Bitrate, codecs, HDR, audio passthrough and subtitles, with tips such as a better audio track. |
| [Tunarr](https://tunarr.com) | `tunarr_schedule_check` | Check every channel's schedule over the guide: closing and reopening times, gaps and overlaps, how soon episodes repeat, channels airing the same episode close together, films shown twice within days, and how many channels are on a series. |
| Tunarr + Jellyfin | `tunarr_guide_refresh` | After a lineup change: regenerate Tunarr's XMLTV, run Jellyfin's guide refresh and check Jellyfin's guide matches Tunarr's for the next day. |
| [Bazarr](https://www.bazarr.media) | `bazarr_missing` | Films and episodes still missing subtitles, items Bazarr ignores because they have no language profile, and throttled providers. |
| | `bazarr_subtitle_search`, `bazarr_download_subtitle` | Search the subtitle providers for one film or episode and download a numbered candidate. |
| [OPNsense](https://opnsense.org) (firewall, DNS, DHCP) | `opnsense_dns_check` | Would Unbound's blocklist block these domains, and which list and policy. |
| | `opnsense_dns_queries` | What one device looked up, grouped by domain, blocked first: did the blocklist get in the way, or is the device resolving elsewhere (VPN, web filter, DoH)? |
| | `opnsense_client` | Find a device by IP, MAC or hostname: its DHCP lease and vendor, reservation and DNS host overrides. |
| | `opnsense_firewall_log` | Recent firewall-log entries for a device grouped into flows, telling refused new connections apart from harmless out-of-state packets. |
| | `opnsense_pin_host` | Give a device a fixed address and `.lan` name (DHCP reservation plus DNS override with PTR); dry run by default. |
| | `opnsense_unpin_host` | Remove a retired device's reservation and host override(s), matched on both IP and name; refuses an active lease unless forced, and any override with aliases; dry run by default. |
| | `opnsense_nat_rules` | Port forwards: what outside connections can reach, from which sources. Needs `opnsense_ro`. |
| | `opnsense_aliases` | Firewall aliases with their contents, current size and last refresh. Needs `opnsense_ro`. |

More services are planned; each one only appears if you configure it.

Read-only tools are marked as such, so you can let your assistant use them
freely and keep approval prompts for tools that change things.

## Quick start

You need [Nix](https://nixos.org) with flakes. Everything else (Python, the
secret-manager CLIs) comes with the package.

1. **Say where your services are**, in `~/.config/jtec-mcp/config.toml`:

   ```toml
   [services.slskd]
   url = "https://slskd.example.lan"
   key_field = "SLSKD_API_KEY"   # only if the secret is a JSON object
   ```

   This file holds no secrets. See [`config.example.toml`](config.example.toml).

2. **Store the API keys** in a secret manager that
   [secretspec](https://secretspec.dev) supports, such as Bitwarden Secrets
   Manager, sops, 1Password, Vault or your OS keyring. By default each key is
   looked up under the service's name (`slskd`, `aurral`); it can be the bare
   key, or a JSON object containing it.

3. **Tell secretspec where to look**, in the server's environment:

   ```sh
   export SECRETSPEC_PROVIDER="bws://<your-project-uuid>"   # Bitwarden example
   export BWS_ACCESS_TOKEN=...                              # the provider's own login
   ```

4. **Add it to Claude Code** (available in every project):

   ```sh
   claude mcp add --scope user jtec -- nix run github:jDmacD/jtec-mcp
   ```

   Or install `packages.default` from this flake and register `jtec-mcp`.

### With Home Manager

The flake has a Home Manager module that writes the config, reads the
provider's token from a file at startup (so sops-nix or agenix secrets work)
and registers the server with Claude Code:

```nix
{
  imports = [ inputs.jtec-mcp.homeManagerModules.default ];

  services.jtec-mcp = {
    enable = true;
    settings.services.slskd = {
      url = "https://slskd.example.lan";
      key_field = "SLSKD_API_KEY";
    };
    secretspec.provider = "bws://<project-uuid>";
    secretFiles.BWS_ACCESS_TOKEN = config.sops.secrets.bws_token.path;
  };
}
```

## How secrets are handled

jtec-mcp never talks to your secret manager itself. The `jtec-mcp` command runs
`secretspec run`, which fetches the keys listed in
[`secretspec.toml`](secretspec.toml) and starts the server with them as
environment variables. That means:

- you can use any secretspec provider, and switch providers without code changes;
- a missing key just means that service's tools aren't offered;
- secretspec records why secrets were read (it asks automated tools for a
  reason); jtec-mcp gives "jtec-mcp server" unless you set `SECRETSPEC_REASON`.

To use different key names, copy `secretspec.toml`, change the `ref` entries,
and set `JTEC_MCP_SECRETSPEC` to your copy.

### An OPNsense API user

Create a separate OPNsense user for jtec-mcp (System ▸ Access ▸ Users) with
no shell or GUI password, give it these privileges, and create an API key for
it. OPNsense privileges are per page, so they include writing those pages
(Unbound settings and Kea DHCPv4); there is no read-only variant.

| Privilege | Used by |
| --- | --- |
| Services: Unbound (`page-services-unbound`) | blocklist test, query log, host overrides, applying Unbound |
| Services: DHCP: Kea(v4) (`page-dhcp-kea-v4`) | leases, reservations, subnets, applying Kea |
| Diagnostics: Logs: Firewall: Live View (`page-diagnostics-logs-firewall-dynamic`) | firewall log |

Store the downloaded `apikey.txt` content (or `{"key": ..., "secret": ...}`)
as the `OPNSENSE` secret.

The port-forward and alias tools (`[services.opnsense_ro]`, secret
`OPNSENSE_RO`) use a second user. The Destination NAT privilege includes
writing, so give this user the deny privilege as well; OPNsense then refuses
to save any change it makes. Don't give that to the first user:
`opnsense_pin_host` would stop working.

| Privilege | Used by |
| --- | --- |
| Firewall: NAT: Destination NAT (`page-firewall-nat-portforward-edit`) | port forwards |
| Firewall: Aliases (`page-firewall-aliases`, read-only) | aliases |
| System: Deny config write (`user-config-readonly`) | keeps the user read-only |

## Contributing

`nix develop` gives you a shell with everything needed; `pytest` runs the tests.
Dependencies are managed with [uv](https://docs.astral.sh/uv/), and the Nix
package is built from `uv.lock` by [uv2nix](https://github.com/pyproject-nix/uv2nix).
[`CLAUDE.md`](CLAUDE.md) describes the code layout and conventions (it's written
for coding agents, but it's the most complete guide for people too).

## License

[MIT](LICENSE)
