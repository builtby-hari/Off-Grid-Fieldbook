# Off-Grid Fieldbook on Windows

The same screens as the Mac app (`app/web/`), served by one small Python program instead of the Mac window. No install, no service, nothing starts with Windows.

## Run it

You need Python 3.11 or newer (standard library only, no packages).

```
app\windows\start-fieldbook.cmd          rem this PC only: http://127.0.0.1:8700
app\windows\start-fieldbook.cmd -Lan     rem phones on the home network can open it too
```

The window that opens is Fieldbook. Close it to stop Fieldbook. A Desktop shortcut to `start-fieldbook.cmd` is all you need.

Or run the server directly: `python app\windows\server.py [--lan] [--port 8700] [--data <folder>] [--library <folder>] [--open]`.

## Your data

Everything you save lives in `%LOCALAPPDATA%\OffGridFieldbook\` (or the folder in `OFFGRID_DATA`), with the same layout as the Mac: `records.json`, `media\` (photos), `backups\` (the last 40 versions of each file) and `packs\` (map packs). `content\` can hold the same folders as the Mac app's Content (`books\`, `shelf\`, `plants\`, `learn\`, `maps\`, `docs\`).

`config.json` in that folder is created on the first run. The main setting is `library_root`: the folder that holds the offline library kit. Setting it fills in the rest:

| Setting | Filled in from `library_root` |
|---|---|
| `kiwix_serve` | `<root>\kiwix-tools\kiwix-serve.exe` |
| `kiwix_library` | `<root>\library.xml` |
| `library_dirs` | `<root>\zim` |
| `pack_roots`, `maps_dirs`, `packs_home` | `<root>\maps` (and `<root>\maps\packs`) |

Other settings: `kiwix_url` (default `http://127.0.0.1:8090/`), `plans_dirs` (your plan pages), `ollama_url`, `ollama_app`, `ask_model`, `ask_num_ctx`, `ask_passages`, `ask_think` (false: the model answers straight away; true lets a reasoning model think first, which is slower).

## What works

- **Home, Map, My Place, Learn, Plan, Search, Offline check, Get maps**: the unchanged screens from `app/web/`.
- **Learn**: if there is no built `learn\catalog.json`, the server builds the catalog and search index from `content/library` with the same code as `tools/library/build_index.py` (converted manuals only; PDF page text needs the Mac's Swift tool for now).
- **Records**: the same revision check as the Mac. A save based on an old read is refused with 409, and the screen merges and retries, so two tabs never overwrite each other. The last 40 versions are kept.
- **Maps**: packs (`<root>\<state>\pack.json`) and loose `.pmtiles` files are served with HTTP Range, which PMTiles needs. A new pack shows up on the Map screen without a restart.
- **Wiki library**: the `#wiki/...` route goes through `/wiki/` to `kiwix-serve`. If the reader is not running, Fieldbook starts it the first time you open Learn, the wiki or Ask (from `kiwix_serve` and `kiwix_library`), and stops it again when Fieldbook closes. If the library is still downloading, the Wiki tab says so instead of failing.
- **Ask** (Windows only for now): the Ask tab searches the wiki library with Kiwix full-text search, reads the top articles, and has the local Ollama model answer with numbered links to those articles. If Ollama is not running, Fieldbook starts the Ollama app and waits for it.

## Phones (`-Lan`)

The server listens on every network address, so a phone on the same Wi-Fi can open `http://<this PC's address>:8700`. Phones can read everything but cannot change records, upload photos or start map downloads: those are accepted only from this PC. There is no login, so only use `-Lan` on a network you trust. Windows Firewall will ask (or needs an inbound rule for port 8700) the first time.

## Tests

```
python app\windows\test_server.py
```

They start the real server with a throwaway data folder and stand-in Kiwix and Ollama servers, so they need neither installed.
