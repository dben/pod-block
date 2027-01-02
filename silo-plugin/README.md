# Podcast Requests for Silo

A [Silo](https://github.com/Silo-Server/silo-server) plugin that adds a
Podcast Requests page. People browse Apple's podcast charts or search, and
the shows they request are added to pod-block.

- **Discover** has the top podcasts and nine genres. Explore all shows the
  whole chart.
- **Yours** lists what you requested, and whether episodes are ready.
- There's no approval step: a request adds the podcast at once. Nothing
  downloads until someone picks episodes in pod-block, or turns on "Download
  new episodes" for the show.

## Install

1. Get the zip for your Silo server's processor: `amd64` for Intel and AMD,
   `arm64` for ARM. They're at the bottom of each
   [CI run](https://github.com/dben/pod-block/actions/workflows/ci.yml), under
   Artifacts. Download while signed in to GitHub, or
   [build your own](#build).
2. In pod-block, open **Account** and press **Make a key** under **API key
   for apps**.
3. In Silo, open **Admin > Integrations > Plugins > Catalog**, choose
   **Install from a file** and upload the zip. Silo marks it as unverified,
   as it does any plugin from a file.
4. Fill in the settings, press **Check Connection**, then save.

| Setting | What |
| --- | --- |
| Address | pod-block, as the Silo server reaches it, such as `http://pod-block:8000` |
| API key | the key from step 2 |
| Podcast libraries | whose page it is: see below |
| Charts from | two-letter country code; `us` when blank |

To update, upload the newer zip. The settings stay.

After a reset of the key in pod-block, enter the new one here.

## Who can open it

The page opens for people whose account can see a podcast library in Silo.
Silo doesn't tell plugins what a library holds, so the plugin goes by name:

| Podcast libraries | Opens for people who can see |
| --- | --- |
| blank | any library with "podcast" in its name |
| `Podcasts, Talk shows` | either of these |
| `*` | everyone |

Everyone else gets a short message in place of the page, and can't search or
request. The link stays in their sidebar, because Silo shows a plugin's link
to every user.

Access goes by account, so all profiles of an account have the same.
Requests are kept per profile.

## Build

Needs Go 1.26 or newer, `jq` and `zip`.

```sh
go test ./...
./build.sh      # the zips go in dist/
```

Raise `version` in `manifest.json` with each change that people install.

| File | What |
| --- | --- |
| `manifest.json` | what Silo reads: name, routes, settings |
| `main.go` | answers the page's requests, and decides who it opens for |
| `podblock.go` | calls [pod-block's API](../WEBAPP.md#the-api-and-podcast-requests) |
| `page/` | the page |

The page's font is Plus Jakarta Sans, under the
[SIL Open Font License](page/plus-jakarta-sans-LICENSE.txt).
