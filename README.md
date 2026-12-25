# Spotify account migration

Copies playlists, followed artists and podcasts from Nani's old Spotify account to the new one.
It needs Python and nothing else. The old account is only read, never changed.

## One-time setup (Wren)

1. Open the [Spotify developer dashboard](https://developer.spotify.com/dashboard) and sign in with
   your own account. The app's owner needs Premium, which is why it should be yours.
2. Create an app. Any name works. Select **Web API**, and set the redirect URI to exactly
   `http://127.0.0.1:8888/callback`
3. In the app's **User Management**, add Nani's old account (name and the email it uses).
   Add the new account there too once it exists. Up to five people besides you can be added.
4. Copy the app's **Client ID**. The tool asks for it on the first run and remembers it.
   The client secret is not needed.

## Running it

The export can be done now, before the new account exists. Nani signs in as the **old** account:

```powershell
python migrate.py export
```

To take liked songs, saved albums or saved episodes along as well:

```powershell
python migrate.py export --include liked albums episodes
```

Once the new account exists and is in User Management, Nani signs in as the **new** account:

```powershell
python migrate.py import
```

Then compare the two:

```powershell
python migrate.py verify
```

Each command opens Spotify's own sign-in page and shows which account it got before doing anything.
The browser may still be signed in as somebody else. Choose "Not you?" there, or paste the link from
the terminal into a private window.

If a run is interrupted, or Spotify says the quota is used up, run the same command again later.
It continues without adding anything twice. Avoid editing the new playlists until the import is done.

## What is copied

- Nani's own playlists: name, description, order, songs and podcast episodes, public or private,
  collaborative setting, and uploaded cover pictures.
- Playlists by other people that Nani follows: followed again, not duplicated.
- Followed artists and podcasts.

## What is not

- Playlist folders. Spotify's API doesn't expose them.
- Local files in playlists, and songs Spotify has removed. The export lists them by name.
- The dates songs were added, and listening history and recommendations.
- Membership in other people's collaborative playlists. Nani has to be invited again to edit those.
- Followed friends. The API only lists followed artists.

## Files

`data/` holds the export and the import progress. It is a copy of Nani's library, so delete it when
you're done. Sign-ins are never saved to disk.

`python -m unittest test_migrate` runs the tool against a fake Spotify on this computer.
