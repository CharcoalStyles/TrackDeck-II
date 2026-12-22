# Dashboard

React + Vite + TypeScript, served by the backend from `dist/`. Six pages: Home (today and captures),
Chat, Reminders, Day planning, Settings and Admin.

```bash
npm install
npm run dev        # http://localhost:5173, proxies API calls to the backend on :8000
npm run build      # type-checks, then writes dist/
npm run gen:types  # rebuilds src/api/schema.ts; run it with the backend up after any API change
```

A page and an API route can share a path (`/settings`). A browser navigation, which asks for
`text/html`, gets the page and `fetch()` gets the JSON, both in `vite.config.ts` and in
`backend/main.py`. A new top-level API path needs adding to `API_PATHS` in `vite.config.ts`.
