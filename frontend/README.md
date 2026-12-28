# Beets Web React Frontend

This is the production React frontend for Beets Web Control. Flask serves the built static export from wherever `beets-web-manager` is running; Next.js is used for local development and production builds.

## Commands

```powershell
npm install
npm run dev
npm run typecheck
npm run build
npm run preview
```

During local development, Next runs at `http://localhost:3000` and rewrites `/api/*` to `http://localhost:8337` by default (a running `beets-web-manager` backend). Set `DEV_API_PROXY_TARGET` to point at a different host if the backend isn't running locally.

## Stack

- Next.js static export + React + TypeScript
- Tailwind CSS through `@tailwindcss/postcss`
- MUI / Material UI with Emotion
- Headless UI for React

## Live Routes

- `/library`: library browser, attention filter, cached art, genre coverage and genre tagging jobs.
- `/import`: AI Batch Intake, Import Review, Lidarr Wanted status/actions, and History.
- `/clean`: duplicates, album-track integrity, artist-folder merge, and no-audio folder cleanup.
- `/import?tab=playlists` (Workbench > Playlists): make or import a playlist (link, M3U, track list), preview matches, download and import missing tracks, run/resume the pipeline, repair review rows and sync to Plex. `/playlists` redirects here.
- `/jobs`: global job monitor with filters, logs, retry, kill, and clear actions.
- `/config`: integration status, library health, MusicBrainz coverage, config.yaml editor, restart.

## Build output

`next.config.mjs` uses `output: 'export'` for production builds and a dev-only `/api/*` rewrite. `npm run build` writes Next's raw export to `out/` and syncs it to `dist/`, which Flask serves directly -- `/_next/static/...` chunks from `frontend/dist/_next/static/`, and the React entrypoint for direct browser loads of app routes like `/library` and `/config`. The published Docker image (see the repository root README) builds this automatically; no manual copy step is needed for a container deployment.